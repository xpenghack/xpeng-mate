"""Built-in lightweight read-only Web Dashboard server (``xpengmate serve``).

Pure-stdlib ``ThreadingHTTPServer`` serving the offline HTML telemetry report
and a read-only JSON status endpoint directly from the SQLite database:

- ``GET /`` (or ``GET /index.html``): live HTML report rendered via
  :func:`xpengmate.webreport.render_html` (supports ``?days=N&vin=...``).
- ``GET /api/status``: read-only JSON summary of vehicles, latest snapshots
  (including tire pressures and coordinates when present), and row counts.
  Zero credentials are loaded or exposed.
- ``GET /healthz``: ``{"ok": true, "version": ..., "db_exists": ...}``.

Binds ``127.0.0.1:8080`` by default so the dashboard stays local unless the
operator explicitly passes ``--host``. Opens a short-lived :class:`Database`
per request to honor SQLite's thread-locality rule under WAL mode.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .analytics_ext import compute_local_bms_health
from .charge_compare import build_charge_comparison, render_charge_compare_html
from .errors import ConfigurationError
from .gb32960 import (
    build_cell_health_summary,
    compare_cell_snapshots,
    render_bms_cell_report_html,
    render_bms_diff_html,
)
from .live_ui import render_live_cockpit_html
from .local_ingest import MAX_INGEST_BODY_BYTES, ingest_local_payload, sanitize_float
from .models import UNKNOWN_UNIT
from .nav_queue import NavCommandQueue, parse_trip_payload, render_nav_sender_html
from .storage import Database
from .track_export import (
    build_geojson_from_tracks,
    fetch_trip_tracks,
    render_gpx_from_tracks,
    render_kml_from_tracks,
)
from .vehicle_models import vehicle_model_label
from .webreport import render_html

_LOGGER = logging.getLogger(__name__)
_TRIP_TRACK_ROUTE_RE = re.compile(r"^/api/trips/(\d+)\.(gpx|kml|geojson)$")

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_DAYS",
    "CloudPiggybackTrigger",
    "build_status_payload",
    "dispatch_request",
    "dispatch_post_request",
    "build_server",
    "serve_forever",
]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_DAYS = 30
_MAX_DAYS = 3650
_REQUEST_SOCKET_TIMEOUT_S = 15.0
_REQUEST_QUEUE_SIZE = 32
_MAX_CONCURRENT_REQUESTS = 32

_SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)
_CSP_HTML = (
    "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)
_CSP_HTML_STATIC = (
    "default-src 'self'; style-src 'unsafe-inline'; script-src 'none'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)
_CSP_DEFAULT = "default-src 'none'; frame-ancestors 'none'"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_days(raw: Optional[str], default_days: int) -> int:
    if raw is None or raw == "":
        return max(0, min(int(default_days), _MAX_DAYS))
    try:
        val = int(raw)
    except ValueError:
        return max(0, min(int(default_days), _MAX_DAYS))
    if val <= 0:
        return 0
    return min(val, _MAX_DAYS)


def _row_field(row: Any, name: str) -> Any:
    if row is None:
        return None
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def _redact_vin(vin: Any) -> Any:
    if vin is None:
        return None
    if not isinstance(vin, str) or len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def _load_teslamate_summary_fn() -> Any:
    """Lazily load ``build_teslamate_summary`` if available."""
    for mod_name in (".analytics_ext", ".stats", ".analytics"):
        try:
            import importlib
            mod = importlib.import_module(mod_name, package=__package__)
            fn = getattr(mod, "build_teslamate_summary", None)
            if callable(fn):
                return fn
        except ImportError:
            continue
    return None


_SENSITIVE_ANALYTICS_KEYS = frozenset({
    "plate_no",
    "plate",
    "latitude",
    "longitude",
    "lat",
    "lon",
    "lng",
})


def _redact_analytics(
    obj: Any,
    raw_vin: str,
    masked_vin: Any,
    raw_plate: Optional[str] = None,
) -> Any:
    """Recursively strip VIN, plate numbers and coordinates from analytics data."""
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for key, value in obj.items():
            kl = key.lower()
            if kl in _SENSITIVE_ANALYTICS_KEYS:
                cleaned[key] = None
            elif kl == "vin" and isinstance(value, str):
                cleaned[key] = masked_vin if value == raw_vin else _redact_vin(value)
            else:
                cleaned[key] = _redact_analytics(value, raw_vin, masked_vin, raw_plate)
        return cleaned
    if isinstance(obj, list):
        return [_redact_analytics(item, raw_vin, masked_vin, raw_plate) for item in obj]
    if isinstance(obj, str):
        text = obj
        if raw_vin and raw_vin in text:
            text = text.replace(raw_vin, str(masked_vin))
        if raw_plate and raw_plate in text:
            text = text.replace(raw_plate, "***")
        return text
    return obj


def build_status_payload(db_path: Path, *, redact: bool = False) -> Dict[str, Any]:
    """Build the read-only ``/api/status`` JSON payload from ``db_path``."""
    exists = db_path.exists()
    payload: Dict[str, Any] = {
        "ok": True,
        "version": __version__,
        "generated_at": _utc_now_iso(),
        "db_exists": exists,
        "unit_status": UNKNOWN_UNIT,
        "vehicles": [],
    }
    if redact:
        payload["redacted"] = True
    if not exists:
        return payload

    summary_fn = _load_teslamate_summary_fn()
    db = Database(db_path, read_only=True)
    try:
        vehicles_out: List[Dict[str, Any]] = []
        for v in db.vehicles():
            vin = v["vin"]
            raw_plate = _row_field(v, "plate_no")
            masked_vin = _redact_vin(vin)
            code = _row_field(v, "vehicle_type_code")
            name = _row_field(v, "vehicle_type_name")
            latest = db.latest_state(vin)
            state_out: Optional[Dict[str, Any]] = None
            if latest is not None:
                lat = None if redact else _row_field(latest, "latitude")
                lon = None if redact else _row_field(latest, "longitude")
                state_out = {
                    "observed_at": _row_field(latest, "observed_at"),
                    "battery_soc": _row_field(latest, "battery_soc"),
                    "available_distance": _row_field(latest, "available_distance"),
                    "total_mileage": _row_field(latest, "total_mileage"),
                    "charging": _row_field(latest, "charging"),
                    "driver_door_lock_st": _row_field(latest, "driver_door_lock_st"),
                    "hvac_on": _row_field(latest, "hvac_on"),
                    "latitude": lat,
                    "longitude": lon,
                    "tires": {
                        "fl": _row_field(latest, "tire_fl"),
                        "fr": _row_field(latest, "tire_fr"),
                        "rl": _row_field(latest, "tire_rl"),
                        "rr": _row_field(latest, "tire_rr"),
                        "updated_at": _row_field(latest, "tire_updated_at"),
                        "unit": UNKNOWN_UNIT,
                    },
                }
            entry: Dict[str, Any] = {
                "vin": masked_vin if redact else vin,
                "plate_no": None if redact else raw_plate,
                "vehicle_type_code": code,
                "vehicle_type_name": name,
                "model_label": vehicle_model_label(code, name),
                "counts": db.stats(vin),
                "latest_state": state_out,
            }
            local_bms = db.latest_local_bms(vin)
            if local_bms is not None:
                entry["local_bms_count"] = db.local_bms_count(vin)
                entry["latest_local_bms"] = {
                    "observed_at": _row_field(local_bms, "observed_at"),
                    "source": _row_field(local_bms, "source"),
                    "odometer_km": _row_field(local_bms, "odometer_km"),
                    "soc_hv": _row_field(local_bms, "soc_hv"),
                    "soh_display": _row_field(local_bms, "soh_display"),
                    "soh_calc": _row_field(local_bms, "soh_calc"),
                    "soh_nvm": _row_field(local_bms, "soh_nvm"),
                    "cell_diff_mv": _row_field(local_bms, "cell_diff_mv"),
                    "insulation_kohm": _row_field(local_bms, "insulation_kohm"),
                    "volt_12v": _row_field(local_bms, "volt_12v"),
                    "soc_12v": _row_field(local_bms, "soc_12v"),
                    "pack_volt": _row_field(local_bms, "pack_volt"),
                    "emmc_life": _row_field(local_bms, "emmc_life"),
                    "dtc_active_count": _row_field(local_bms, "dtc_active_count"),
                }
            if summary_fn is not None:
                try:
                    analytics = summary_fn(db, vin=vin)
                except Exception:
                    analytics = None
                if analytics:
                    entry["analytics"] = (
                        _redact_analytics(
                            analytics,
                            vin,
                            masked_vin,
                            raw_plate if isinstance(raw_plate, str) else None,
                        )
                        if redact
                        else analytics
                    )
            vehicles_out.append(entry)
        payload["vehicles"] = vehicles_out
    finally:
        db.close()
    return payload


def _empty_db_html(db_path: Path, *, redact: bool = False) -> str:
    if redact:
        db_line = "<p>数据库文件尚未创建（脱敏模式下已隐藏本地路径）</p>"
    else:
        safe_path = html.escape(str(db_path), quote=True)
        db_line = f"<p>数据库文件尚未创建：<code>{safe_path}</code></p>"
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>XPengMate Dashboard</title>"
        "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;"
        "background:#0f172a;color:#e2e8f0;margin:0;padding:48px 24px}"
        ".card{max-width:640px;margin:0 auto;background:#1e293b;border:1px solid #334155;"
        "border-radius:12px;padding:28px}code{background:#0f172a;padding:2px 6px;"
        "border-radius:4px;color:#38bdf8}</style></head><body><div class='card'>"
        "<h1>XPengMate Dashboard</h1>"
        f"{db_line}"
        "<p>请先运行 <code>xpengmate collect</code> 或 <code>xpengmate daemon</code> "
        "采集遥测数据，刷新此页面即可查看离线图表。</p>"
        "</div></body></html>"
    )


def dispatch_request(
    db_path: Path,
    target: str,
    *,
    default_days: int = DEFAULT_DAYS,
    redact: bool = False,
    local_ingest_enabled: bool = False,
    headers: Optional[Mapping[str, str]] = None,
    ingest_token: Optional[str] = None,
    allow_local_ingest: bool = False,
    nav_queue: Optional[NavCommandQueue] = None,
) -> Tuple[int, str, bytes]:
    """Pure request router for testing and HTTP handling.

    Returns ``(status_code, content_type, body_bytes)``.
    """
    parsed = urlsplit(target)
    route = parsed.path or "/"
    query = parse_qs(parsed.query, keep_blank_values=False)

    if route == "/healthz":
        body = json.dumps(
            {
                "ok": True,
                "version": __version__,
                "db_exists": db_path.exists(),
                "local_ingest_enabled": bool(local_ingest_enabled),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route == "/api/status":
        body = json.dumps(
            build_status_payload(db_path, redact=redact),
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route == "/api/bms":
        vin = (query.get("vin") or [None])[0] or None
        payload: Dict[str, Any] = {
            "ok": True,
            "version": __version__,
            "generated_at": _utc_now_iso(),
            "db_exists": db_path.exists(),
            "redacted": bool(redact),
        }
        if db_path.exists():
            db = Database(db_path, read_only=True)
            try:
                vehicles = db.vehicles()
                target_vin = vin or (str(vehicles[0]["vin"]) if vehicles else None)
                if target_vin:
                    cell_summary = build_cell_health_summary(db, vin=target_vin)
                    local_health = compute_local_bms_health(db, target_vin).to_dict()
                    if redact:
                        local_health["vin"] = _redact_vin(target_vin)
                    payload["vin"] = _redact_vin(target_vin) if redact else target_vin
                    payload["cell_health"] = cell_summary
                    payload["local_bms_health"] = local_health
            finally:
                db.close()
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route == "/api/bms/diff":
        vin = (query.get("vin") or [None])[0] or None
        older_s = (query.get("older") or [None])[0]
        newer_s = (query.get("newer") or [None])[0]
        older_ts = _parse_optional_float(older_s)
        newer_ts = _parse_optional_float(newer_s)
        payload = {
            "ok": True,
            "version": __version__,
            "generated_at": _utc_now_iso(),
            "db_exists": db_path.exists(),
            "redacted": bool(redact),
        }
        if db_path.exists():
            db = Database(db_path, read_only=True)
            try:
                payload["diff"] = compare_cell_snapshots(
                    db, vin=vin, older_ts=older_ts, newer_ts=newer_ts
                )
            finally:
                db.close()
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route == "/api/trips":
        vin = (query.get("vin") or [None])[0] or None
        limit_raw = (query.get("limit") or ["50"])[0]
        try:
            limit = max(1, min(200, int(limit_raw)))
        except (TypeError, ValueError):
            limit = 50
        payload = {
            "ok": True,
            "version": __version__,
            "generated_at": _utc_now_iso(),
            "redacted": bool(redact),
            "trips": [],
        }
        if db_path.exists():
            db = Database(db_path, read_only=True)
            try:
                vehicles = db.vehicles()
                target_vin = vin or (str(vehicles[0]["vin"]) if vehicles else None)
                if target_vin:
                    payload["vin"] = _redact_vin(target_vin) if redact else target_vin
                    trip_rows = db.trips(target_vin, limit=limit)
                    items: List[Dict[str, Any]] = []
                    for tr in trip_rows:
                        tid = int(tr["trip_id"])
                        track_pts: List[List[float]] = []
                        if not redact:
                            for pt in db.aggregate(
                                "SELECT x, y FROM trip_track_points WHERE vin=? AND trip_id=? ORDER BY seq ASC",
                                (target_vin, tid),
                            ).fetchall():
                                if pt["x"] is not None and pt["y"] is not None:
                                    track_pts.append([float(pt["x"]), float(pt["y"])])
                        items.append(
                            {
                                "trip_id": tid,
                                "start_ts_ms": _row_field(tr, "start_ts_ms"),
                                "end_ts_ms": _row_field(tr, "end_ts_ms"),
                                "duration_ms": _row_field(tr, "duration_ms"),
                                "distance": _row_field(tr, "distance"),
                                "assisted_distance": _row_field(tr, "assisted_distance"),
                                "avg_speed": _row_field(tr, "avg_speed"),
                                "max_speed": _row_field(tr, "max_speed"),
                                "energy_per_distance": _row_field(tr, "energy_per_distance"),
                                "start_location": None if redact else _row_field(tr, "start_location"),
                                "end_location": None if redact else _row_field(tr, "end_location"),
                                "track_points": track_pts,
                            }
                        )
                    payload["trips"] = items
            finally:
                db.close()
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    trip_match = _TRIP_TRACK_ROUTE_RE.match(route)
    if trip_match:
        if redact:
            body = json.dumps(
                {
                    "error": "redacted",
                    "detail": "GPS track export is disabled in --redact mode",
                },
                ensure_ascii=False,
            ).encode("utf-8")
            return 403, "application/json; charset=utf-8", body
        tid = int(trip_match.group(1))
        fmt = trip_match.group(2)
        vin = (query.get("vin") or [None])[0] or None
        if not db_path.exists():
            body = json.dumps({"error": "not_found", "trip_id": tid}, ensure_ascii=False).encode("utf-8")
            return 404, "application/json; charset=utf-8", body
        db = Database(db_path, read_only=True)
        try:
            vehicles = db.vehicles()
            targets = [vin] if vin else [str(v["vin"]) for v in vehicles]
            tracks: List[Dict[str, Any]] = []
            for target_vin in targets:
                tracks.extend(fetch_trip_tracks(db, target_vin, trip_id=tid))
            if not any(tr.get("points") for tr in tracks):
                body = json.dumps({"error": "not_found", "trip_id": tid}, ensure_ascii=False).encode("utf-8")
                return 404, "application/json; charset=utf-8", body
            if fmt == "geojson":
                fc = build_geojson_from_tracks(tracks)
                return (
                    200,
                    "application/geo+json; charset=utf-8",
                    json.dumps(fc, ensure_ascii=False).encode("utf-8"),
                )
            if fmt == "gpx":
                return (
                    200,
                    "application/gpx+xml; charset=utf-8",
                    render_gpx_from_tracks(tracks).encode("utf-8"),
                )
            return (
                200,
                "application/vnd.google-earth.kml+xml; charset=utf-8",
                render_kml_from_tracks(tracks).encode("utf-8"),
            )
        finally:
            db.close()

    if route == "/api/charges/compare":
        vin = (query.get("vin") or [None])[0] or None
        limit_raw = (query.get("limit") or ["8"])[0]
        try:
            limit = max(1, min(20, int(limit_raw)))
        except (TypeError, ValueError):
            limit = 8
        payload = {
            "ok": True,
            "version": __version__,
            "generated_at": _utc_now_iso(),
            "db_exists": db_path.exists(),
            "redacted": bool(redact),
        }
        if db_path.exists():
            db = Database(db_path, read_only=True)
            try:
                payload["comparison"] = build_charge_comparison(
                    db, vin=vin, limit=limit, redact=redact
                )
            finally:
                db.close()
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route in ("/charges/compare", "/charges-compare.html"):
        if not db_path.exists():
            return 200, "text/html; charset=utf-8", _empty_db_html(db_path, redact=redact).encode("utf-8")
        vin = (query.get("vin") or [None])[0] or None
        limit_raw = (query.get("limit") or ["8"])[0]
        try:
            limit = max(1, min(20, int(limit_raw)))
        except (TypeError, ValueError):
            limit = 8
        db = Database(db_path, read_only=True)
        try:
            doc = render_charge_compare_html(db, vin=vin, limit=limit)
        finally:
            db.close()
        return 200, "text/html; charset=utf-8", doc.encode("utf-8")

    if route in ("/live", "/live.html"):
        return 200, "text/html; charset=utf-8", render_live_cockpit_html().encode("utf-8")

    if route in ("/nav", "/nav.html"):
        return 200, "text/html; charset=utf-8", render_nav_sender_html().encode("utf-8")

    if route in ("/api/nav/pending", "/api/nav/latest"):
        auth_err = _check_ingest_auth(
            headers=headers,
            ingest_token=ingest_token,
            allow_local_ingest=allow_local_ingest,
        )
        if auth_err is not None:
            return auth_err
        q = nav_queue if nav_queue is not None else NavCommandQueue(db_path)
        if route == "/api/nav/pending":
            since_id = (query.get("since_id") or [None])[0] or None
            wait_raw = (query.get("wait") or ["0"])[0]
            try:
                wait_s = max(0.0, min(25.0, float(wait_raw)))
            except ValueError:
                wait_s = 0.0
            cmd = q.wait_pending(since_id=since_id, wait_s=wait_s)
            body = json.dumps(
                {"ok": True, "has_command": cmd is not None, "command": cmd},
                ensure_ascii=False,
            ).encode("utf-8")
            return 200, "application/json; charset=utf-8", body
        limit_raw = (query.get("limit") or ["10"])[0]
        try:
            lim = max(1, min(50, int(limit_raw)))
        except ValueError:
            lim = 10
        body = json.dumps({"ok": True, "items": q.latest(limit=lim)}, ensure_ascii=False).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route in ("/bms/diff", "/bms-diff.html"):
        if not db_path.exists():
            return 200, "text/html; charset=utf-8", _empty_db_html(db_path, redact=redact).encode("utf-8")
        vin = (query.get("vin") or [None])[0] or None
        older_ts = _parse_optional_float((query.get("older") or [None])[0])
        newer_ts = _parse_optional_float((query.get("newer") or [None])[0])
        db = Database(db_path, read_only=True)
        try:
            doc = render_bms_diff_html(db, vin=vin, older_ts=older_ts, newer_ts=newer_ts)
        finally:
            db.close()
        return 200, "text/html; charset=utf-8", doc.encode("utf-8")

    if route in ("/", "/index.html"):
        if not db_path.exists():
            return 200, "text/html; charset=utf-8", _empty_db_html(db_path, redact=redact).encode("utf-8")
        days = _parse_days((query.get("days") or [None])[0], default_days)
        vin = (query.get("vin") or [None])[0] or None
        db = Database(db_path, read_only=True)
        try:
            try:
                doc = render_html(db, vin=vin, days=days, redact=redact)
            except ConfigurationError:
                body = json.dumps({"error": "not_found"}, ensure_ascii=False).encode("utf-8")
                return 404, "application/json; charset=utf-8", body
        finally:
            db.close()
        return 200, "text/html; charset=utf-8", doc.encode("utf-8")

    if route in ("/bms", "/bms.html"):
        if not db_path.exists():
            return 200, "text/html; charset=utf-8", _empty_db_html(db_path, redact=redact).encode("utf-8")
        vin = (query.get("vin") or [None])[0] or None
        db = Database(db_path, read_only=True)
        try:
            doc = render_bms_cell_report_html(db, vin=vin)
        finally:
            db.close()
        return 200, "text/html; charset=utf-8", doc.encode("utf-8")

    body = json.dumps({"error": "not_found", "path": route}, ensure_ascii=False).encode("utf-8")
    return 404, "application/json; charset=utf-8", body


def _parse_optional_float(raw: Optional[str]) -> Optional[float]:
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if val != val or val in (float("inf"), float("-inf")):
        return None
    return val


def _extract_bearer_token(headers: Optional[Mapping[str, str]]) -> str:
    if not headers:
        return ""
    norm = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    direct = norm.get("x-ingest-token", "")
    if direct:
        return direct
    auth = norm.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


class CloudPiggybackTrigger:
    """Event-driven cloud ``live-poll`` piggyback triggered ONLY on natural car wakeups.

    Never polls on a timer and never wakes a sleeping vehicle. When
    ``POST /api/ingest/local`` receives a fresh, non-stale vehicle telemetry
    payload (e.g. natural morning self-check, DC-DC top-up, driving, or
    charging), it runs at most one asynchronous ``poll_once_to_db`` within the
    configured cooldown window to refresh cloud-only fields (TPMS tire
    pressures, remaining range, door lock state, cabin temperature).
    """

    def __init__(
        self,
        db_path: Path,
        env_path: Path,
        *,
        geofence_file: Optional[Path] = None,
        park_cooldown_s: float = 7200.0,
        active_cooldown_s: float = 300.0,
        timeout_s: float = 15.0,
        poll_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.env_path = Path(env_path)
        self.geofence_file = Path(geofence_file) if geofence_file else None
        self.park_cooldown_s = max(60.0, float(park_cooldown_s))
        self.active_cooldown_s = max(60.0, float(active_cooldown_s))
        self.timeout_s = max(3.0, float(timeout_s))
        self._poll_fn = poll_fn
        self._lock = threading.Lock()
        self._running = False
        self._last_triggered_at: float = 0.0

    @staticmethod
    def _is_truthy_flag(val: Any) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            # Only explicit binary flag 1 is truthy; reject ECU sleep sentinels (255, -1, Inf, NaN).
            return val == 1
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return False

    @staticmethod
    def classify_wakeup(payload: Mapping[str, Any]) -> Optional[str]:
        """Return ``'active'``, ``'parked'``, or ``None`` (do not trigger).

        Strictly ignores stale heartbeats (truthy ``gb_stale``) and rejects
        ECU sleep sentinels / ``bool`` coercions so a sleeping vehicle is
        never disturbed.
        """
        if not isinstance(payload, Mapping):
            return None
        if CloudPiggybackTrigger._is_truthy_flag(payload.get("gb_stale")):
            return None

        speed_s = sanitize_float(
            payload.get("speed_kmh"), lo=0.0, hi=350.0, reject_sentinels=True
        )
        speed_f = speed_s if speed_s is not None else 0.0
        curr_s = sanitize_float(
            payload.get("pack_current"), lo=-1500.0, hi=1500.0, reject_sentinels=True
        )
        # Reject negative byte/word sentinel magnitudes (-255, -1000, -65535) as well.
        if curr_s is not None and abs(curr_s) in (255.0, 65535.0):
            curr_s = None
        curr_f = curr_s if curr_s is not None else 0.0
        charging = CloudPiggybackTrigger._is_truthy_flag(payload.get("charging"))
        dcdc_on = (
            CloudPiggybackTrigger._is_truthy_flag(payload.get("dcdc_on"))
            or CloudPiggybackTrigger._is_truthy_flag(payload.get("dcdc_active"))
        )
        ev = str(payload.get("t4g_event") or "").strip().lower()

        if charging or speed_f > 0.5 or abs(curr_f) >= 1.5:
            return "active"
        if dcdc_on or abs(curr_f) >= 0.05 or ev in ("gb_active", "gb_state", "gps_move"):
            return "parked"
        return None

    def maybe_trigger(
        self,
        payload: Mapping[str, Any],
        *,
        now_ts: Optional[float] = None,
        background: bool = True,
    ) -> bool:
        """Fire one cloud poll if ``payload`` indicates a fresh wakeup past cooldown."""
        mode = self.classify_wakeup(payload)
        if mode is None:
            return False
        now = float(now_ts) if now_ts is not None else time.time()
        cooldown = self.active_cooldown_s if mode == "active" else self.park_cooldown_s

        with self._lock:
            if self._running:
                return False
            if self._last_triggered_at > 0 and (now - self._last_triggered_at) < cooldown:
                return False
            self._running = True
            self._last_triggered_at = now

        def _worker() -> None:
            try:
                if self._poll_fn is not None:
                    self._poll_fn()
                else:
                    from .cloud_live import poll_once_to_db
                    from .live_sessions import LiveSessionProcessor
                    from .geofence import FenceSet

                    fences = (
                        FenceSet.load(self.geofence_file)
                        if self.geofence_file and self.geofence_file.is_file()
                        else None
                    )
                    poll_once_to_db(
                        self.db_path,
                        env_path=self.env_path,
                        timeout=self.timeout_s,
                        redact=True,
                        processor=LiveSessionProcessor(fences=fences),
                    )
            except Exception as exc:
                _LOGGER.warning("cloud piggyback poll failed: %s", type(exc).__name__)
                print(
                    json.dumps(
                        {"event": "cloud_piggyback", "ok": False, "error": type(exc).__name__}
                    ),
                    flush=True,
                )
            else:
                print(
                    json.dumps({"event": "cloud_piggyback", "ok": True, "mode": mode}),
                    flush=True,
                )
            finally:
                with self._lock:
                    self._running = False

        if background:
            t = threading.Thread(target=_worker, name="xpengmate-piggyback", daemon=True)
            t.start()
        else:
            _worker()
        return True


def _check_want_openvpn_flag(flag_path: Optional[Path], *, max_age_s: float = 7200.0) -> Optional[bool]:
    """Return True/False if ``flag_path`` is configured, else None."""
    if flag_path is None:
        return None
    try:
        st = os.stat(flag_path)
    except OSError:
        return False
    age = time.time() - st.st_mtime
    if max_age_s > 0 and age > max_age_s:
        return False
    return True


def _check_ingest_auth(
    *,
    headers: Optional[Mapping[str, str]],
    ingest_token: Optional[str],
    allow_local_ingest: bool,
) -> Optional[Tuple[int, str, bytes]]:
    token = (ingest_token or "").strip()
    if not (allow_local_ingest or token):
        body = json.dumps(
            {"error": "local_ingest_disabled", "hint": "start serve with --ingest-token or --allow-local-ingest"},
            ensure_ascii=False,
        ).encode("utf-8")
        return 403, "application/json; charset=utf-8", body
    if token:
        supplied = _extract_bearer_token(headers)
        if not supplied or not hmac.compare_digest(supplied, token):
            body = json.dumps({"error": "unauthorized"}, ensure_ascii=False).encode("utf-8")
            return 401, "application/json; charset=utf-8", body
    return None


def dispatch_post_request(
    db_path: Path,
    target: str,
    body_bytes: bytes,
    *,
    headers: Optional[Mapping[str, str]] = None,
    ingest_token: Optional[str] = None,
    allow_local_ingest: bool = False,
    default_vin: Optional[str] = None,
    piggyback: Optional[CloudPiggybackTrigger] = None,
    want_openvpn_file: Optional[Path] = None,
    nav_queue: Optional[NavCommandQueue] = None,
) -> Tuple[int, str, bytes]:
    """Handle POST routes (``/api/ingest/local``, ``/api/nav/send``, ``/api/nav/ack``)."""
    parsed = urlsplit(target)
    route = parsed.path or "/"
    if route not in ("/api/ingest/local", "/api/nav/send", "/api/nav/ack"):
        body = json.dumps({"error": "not_found", "path": route}, ensure_ascii=False).encode("utf-8")
        return 404, "application/json; charset=utf-8", body

    auth_err = _check_ingest_auth(
        headers=headers,
        ingest_token=ingest_token,
        allow_local_ingest=allow_local_ingest,
    )
    if auth_err is not None:
        return auth_err

    if len(body_bytes) > MAX_INGEST_BODY_BYTES:
        body = json.dumps({"error": "payload_too_large"}, ensure_ascii=False).encode("utf-8")
        return 413, "application/json; charset=utf-8", body

    try:
        parsed_json = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        body = json.dumps({"error": "invalid_json"}, ensure_ascii=False).encode("utf-8")
        return 400, "application/json; charset=utf-8", body

    if route == "/api/nav/send":
        try:
            cmd = parse_trip_payload(parsed_json)
            if bool(parsed_json.get("resolve_only", False)):
                res = {"ok": True, "resolved_only": True, "command": cmd, "summary": cmd.get("summary", "")}
            else:
                q = nav_queue if nav_queue is not None else NavCommandQueue(db_path)
                res = q.enqueue(cmd)
        except ValueError as exc:
            body = json.dumps({"error": "bad_request", "detail": str(exc)}, ensure_ascii=False).encode("utf-8")
            return 400, "application/json; charset=utf-8", body
        body = json.dumps(res, ensure_ascii=False).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    if route == "/api/nav/ack":
        if not isinstance(parsed_json, Mapping):
            body = json.dumps({"error": "bad_request", "detail": "JSON object required"}, ensure_ascii=False).encode("utf-8")
            return 400, "application/json; charset=utf-8", body
        try:
            q = nav_queue if nav_queue is not None else NavCommandQueue(db_path)
            res = q.ack(
                str(parsed_json.get("cmd_id") or ""),
                ok=bool(parsed_json.get("ok", True)),
                detail=str(parsed_json.get("detail") or ""),
            )
        except ValueError as exc:
            body = json.dumps({"error": "bad_request", "detail": str(exc)}, ensure_ascii=False).encode("utf-8")
            return 400, "application/json; charset=utf-8", body
        body = json.dumps(res, ensure_ascii=False).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    try:
        result = ingest_local_payload(db_path, parsed_json, default_vin=default_vin)
    except ValueError as exc:
        body = json.dumps({"error": "bad_request", "detail": str(exc)}, ensure_ascii=False).encode("utf-8")
        return 400, "application/json; charset=utf-8", body

    if piggyback is not None and isinstance(parsed_json, Mapping):
        result["cloud_piggyback_triggered"] = piggyback.maybe_trigger(parsed_json)

    want_ovpn = _check_want_openvpn_flag(want_openvpn_file)
    if want_ovpn is not None:
        result["want_openvpn"] = want_ovpn

    body = json.dumps(result, ensure_ascii=False).encode("utf-8")
    return 200, "application/json; charset=utf-8", body


def build_server(
    db_path: Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    default_days: int = DEFAULT_DAYS,
    redact: bool = False,
    ingest_token: Optional[str] = None,
    allow_local_ingest: bool = False,
    default_vin: Optional[str] = None,
    piggyback: Optional[CloudPiggybackTrigger] = None,
    want_openvpn_file: Optional[Path] = None,
) -> ThreadingHTTPServer:
    """Create a configured ``ThreadingHTTPServer`` (not yet serving)."""
    resolved = Path(db_path)
    ingest_enabled = bool(allow_local_ingest or (ingest_token or "").strip())
    shared_nav_queue = NavCommandQueue(resolved) if ingest_enabled else None

    class _HardenedHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = _REQUEST_QUEUE_SIZE

        def __init__(self, server_address: Tuple[str, int], handler_cls: Any) -> None:
            self._req_semaphore = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)
            super().__init__(server_address, handler_cls)

        def process_request_thread(self, request: Any, client_address: Any) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._req_semaphore.release()

        def process_request(self, request: Any, client_address: Any) -> None:
            if not self._req_semaphore.acquire(blocking=False):
                try:
                    if hasattr(request, "settimeout"):
                        request.settimeout(2.0)
                    body = b'{"error":"server_busy"}'
                    request.sendall(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: application/json; charset=utf-8\r\n"
                        + f"Content-Length: {len(body)}\r\n".encode("ascii")
                        + b"Connection: close\r\n\r\n"
                        + body
                    )
                except OSError:
                    pass
                self.shutdown_request(request)
                return
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._req_semaphore.release()
                raise

    class _DashboardHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            if hasattr(self.request, "settimeout"):
                self.request.settimeout(_REQUEST_SOCKET_TIMEOUT_S)
            super().setup()

        def _csp_for(self, content_type: str) -> str:
            if content_type.startswith("text/html"):
                route = urlsplit(getattr(self, "path", "/") or "/").path or "/"
                if route in ("/live", "/live.html", "/nav", "/nav.html"):
                    return _CSP_HTML
                return _CSP_HTML_STATIC
            return _CSP_DEFAULT

        def _write_response(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for hk, hv in _SECURITY_HEADERS:
                self.send_header(hk, hv)
            self.send_header("Content-Security-Policy", self._csp_for(content_type))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            try:
                if self.path.startswith("/api/nav/pending") and hasattr(self.request, "settimeout"):
                    self.request.settimeout(40.0)
                status, content_type, body = dispatch_request(
                    resolved,
                    self.path,
                    default_days=default_days,
                    redact=redact,
                    local_ingest_enabled=ingest_enabled,
                    headers=dict(self.headers.items()),
                    ingest_token=ingest_token,
                    allow_local_ingest=allow_local_ingest,
                    nav_queue=shared_nav_queue,
                )
            except Exception as exc:  # pragma: no cover - defensive 500 path
                status = 500
                content_type = "application/json; charset=utf-8"
                body = json.dumps(
                    {"error": "internal_error", "detail": type(exc).__name__}
                ).encode("utf-8")
            self._write_response(status, content_type, body)

        def do_POST(self) -> None:  # noqa: N802
            try:
                if self.headers.get("Transfer-Encoding"):
                    self._write_response(
                        400,
                        "application/json; charset=utf-8",
                        json.dumps({"error": "unsupported_transfer_encoding"}).encode("utf-8"),
                    )
                    return
                cl_headers = self.headers.get_all("Content-Length") or []
                if len(cl_headers) > 1:
                    self._write_response(
                        400,
                        "application/json; charset=utf-8",
                        json.dumps({"error": "duplicate_content_length"}).encode("utf-8"),
                    )
                    return
                raw_len = cl_headers[0] if cl_headers else "0"
                try:
                    length = int(raw_len)
                except ValueError:
                    length = -1
                if length < 0:
                    self._write_response(
                        400,
                        "application/json; charset=utf-8",
                        json.dumps({"error": "invalid_content_length"}).encode("utf-8"),
                    )
                    return
                if length > MAX_INGEST_BODY_BYTES:
                    self._write_response(
                        413,
                        "application/json; charset=utf-8",
                        json.dumps({"error": "payload_too_large"}).encode("utf-8"),
                    )
                    return
                body_bytes = self.rfile.read(length) if length > 0 else b""
                status, content_type, body = dispatch_post_request(
                    resolved,
                    self.path,
                    body_bytes,
                    headers=dict(self.headers.items()),
                    ingest_token=ingest_token,
                    allow_local_ingest=allow_local_ingest,
                    default_vin=default_vin,
                    piggyback=piggyback,
                    want_openvpn_file=want_openvpn_file,
                    nav_queue=shared_nav_queue,
                )
            except TimeoutError:
                self._write_response(
                    408,
                    "application/json; charset=utf-8",
                    json.dumps({"error": "request_timeout"}).encode("utf-8"),
                )
                return
            except Exception as exc:  # pragma: no cover - defensive 500 path
                status = 500
                content_type = "application/json; charset=utf-8"
                body = json.dumps(
                    {"error": "internal_error", "detail": type(exc).__name__}
                ).encode("utf-8")
            self._write_response(status, content_type, body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return _HardenedHTTPServer((host, port), _DashboardHandler)


def serve_forever(
    db_path: Path,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    default_days: int = DEFAULT_DAYS,
    redact: bool = False,
    ingest_token: Optional[str] = None,
    allow_local_ingest: bool = False,
    default_vin: Optional[str] = None,
    piggyback: Optional[CloudPiggybackTrigger] = None,
    want_openvpn_file: Optional[Path] = None,
) -> None:
    """Start the dashboard server and block until interrupted."""
    server = build_server(
        db_path,
        host=host,
        port=port,
        default_days=default_days,
        redact=redact,
        ingest_token=ingest_token,
        allow_local_ingest=allow_local_ingest,
        default_vin=default_vin,
        piggyback=piggyback,
        want_openvpn_file=want_openvpn_file,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()

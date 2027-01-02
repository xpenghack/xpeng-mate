"""Multi-stop itinerary parser, geocoder, and 4G/Wi-Fi navigation queue.

Enables the end-to-end ``Gemini itinerary -> homelab queue -> car g6-hub ->
XPeng built-in Amap (com.xiaopeng.montecarlo)`` pipeline over both cellular
4G/5G (HTTPS long-poll) and home Wi-Fi (optional best-effort local MQTT):

- Parses structured multi-stop JSON (``stops`` or ``dest`` + ``via``),
  Gemini Markdown itineraries (fenced JSON, numbered/arrow stop lists), and
  Google / Apple / Amap / ``geo:`` share links.
- Automatically resolves named places without coordinates via Amap Web API
  (when ``AMAP_WEB_KEY`` is set) or OpenStreetMap Nominatim + WGS-84 -> GCJ-02
  conversion (reusing :func:`xpengmate.geofence.wgs84_to_gcj02`).
- Stores commands in SQLite ``nav_commands`` (WAL-safe) and wakes any waiting
  ``GET /api/nav/pending?wait=25`` long-poll immediately via
  :class:`threading.Condition`.
"""

from __future__ import annotations

import json
import math
import os
import re
import socket
import sqlite3
import struct
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .geofence import wgs84_to_gcj02

__all__ = [
    "MAX_WAYPOINTS",
    "DEFAULT_NAV_TTL_S",
    "NavCommandQueue",
    "build_xpengmap_uri",
    "geocode_place",
    "parse_trip_payload",
    "render_nav_sender_html",
]

MAX_WAYPOINTS = 15
DEFAULT_NAV_TTL_S = 1800
_MAX_NAME_LEN = 80

_RAW_COORD_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*[,，]\s*([+-]?\d+(?:\.\d+)?)"
    r"(?:\s*[(\uff08](.*)[)\uff09])?\s*$"
)
_INLINE_COORD_RE = re.compile(
    r"(?<![\d.])([+-]?\d{1,2}\.\d{3,})\s*[,，]\s*([+-]?\d{1,3}\.\d{3,})(?![\d.])"
)
_GOOGLE_PIN_RE = re.compile(r"!3d([+-]?\d+(?:\.\d+)?)!4d([+-]?\d+(?:\.\d+)?)")
_GOOGLE_AT_RE = re.compile(r"@([+-]?\d+(?:\.\d+)?),([+-]?\d+(?:\.\d+)?)(?:[,/]|$)")
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_URL_RE = re.compile(r"(?:https?://[^\s<>\"'）)\]]+|geo:[^\s<>\"'）)\]]+|(?:androidauto|amapuri|androidamap|iosamap)://[^\s<>\"'）)\]]+)")
_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:[-*•·]+|\d+[.)、．:：]|第\s*\d+\s*[站步天]|(?:起点|途经点?|经停|站点|终点|目的地)\s*\d*\s*[:：]?)\s*"
)
_ARROW_SPLIT_RE = re.compile(r"\s*(?:->|-->|=>|→|➔|➜|＞|>)\s*")


GeocodeFn = Callable[[str, Optional[str]], Optional[Dict[str, Any]]]


def _sanitize_label(raw: Any, fallback: str = "目的地") -> str:
    if raw is None:
        return fallback
    text = "".join(
        " " if ch in "\r\n\t" else ch
        for ch in str(raw)
        if ord(ch) >= 32 and ord(ch) != 127
    )
    text = re.sub(r"\s+", " ", text).strip(" -*•·:：,，;；\"'")
    if not text:
        return fallback
    return text[:_MAX_NAME_LEN].rstrip() or fallback


def _valid_coord(lat: Any, lon: Any) -> Optional[Tuple[float, float]]:
    if isinstance(lat, bool) or isinstance(lon, bool):
        return None
    try:
        flat = float(lat)
        flon = float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(flat) and math.isfinite(flon)):
        return None
    if not (-90.0 <= flat <= 90.0 and -180.0 <= flon <= 180.0):
        return None
    if abs(flat) < 1e-6 and abs(flon) < 1e-6:
        return None
    return flat, flon


def _to_gcj02(lat: float, lon: float, detected: str, requested: str) -> Tuple[float, float]:
    eff = detected if requested in ("", "auto") else requested
    if eff == "wgs84":
        return wgs84_to_gcj02(lat, lon)
    return lat, lon


def _first_qs(qs: Mapping[str, List[str]], *keys: str) -> Optional[str]:
    for key in keys:
        vals = qs.get(key)
        if vals and vals[0].strip():
            return vals[0].strip()
    return None


def _parse_url_stop(raw_url: str, requested_sys: str) -> Optional[Dict[str, Any]]:
    parsed = urllib.parse.urlsplit(raw_url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()

    if scheme == "geo":
        coord_part = parsed.path.split(";", 1)[0].strip()
        parts = [p.strip() for p in coord_part.split(",")]
        if len(parts) < 2:
            return None
        coords = _valid_coord(parts[0], parts[1])
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        q_val = _first_qs(qs, "q")
        name = None
        if q_val:
            m = _RAW_COORD_RE.match(q_val)
            if m:
                if coords is None:
                    coords = _valid_coord(m.group(1), m.group(2))
                name = m.group(3)
            else:
                name = q_val
        if coords is None:
            return None
        lat, lon = _to_gcj02(coords[0], coords[1], "wgs84", requested_sys)
        return {"name": _sanitize_label(name), "lat": round(lat, 6), "lon": round(lon, 6)}

    if scheme in ("androidauto", "amapuri", "androidamap", "iosamap"):
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        coords = _valid_coord(_first_qs(qs, "dlat", "lat"), _first_qs(qs, "dlon", "lon"))
        if coords is None:
            return None
        detected = "wgs84" if _first_qs(qs, "dev") == "1" else "gcj02"
        lat, lon = _to_gcj02(coords[0], coords[1], detected, requested_sys)
        name = _first_qs(qs, "dname", "poiname", "name")
        return {"name": _sanitize_label(name), "lat": round(lat, 6), "lon": round(lon, 6)}

    if scheme in ("http", "https"):
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        if "amap.com" in host or "gaode.com" in host:
            coords = None
            name = _first_qs(qs, "name", "poiname", "dname")
            pos = _first_qs(qs, "position")
            if pos and "," in pos:
                p = pos.split(",")
                coords = _valid_coord(p[1], p[0])
            if coords is None:
                to_p = _first_qs(qs, "to")
                if to_p and "," in to_p:
                    p = to_p.split(",")
                    coords = _valid_coord(p[1], p[0])
                    if len(p) >= 3 and not name:
                        name = p[2]
            if coords is None:
                coords = _valid_coord(_first_qs(qs, "dlat", "lat"), _first_qs(qs, "dlon", "lon"))
            if coords is None:
                return None
            lat, lon = _to_gcj02(coords[0], coords[1], "gcj02", requested_sys)
            return {"name": _sanitize_label(name), "lat": round(lat, 6), "lon": round(lon, 6)}

        if "google." in host or "apple.com" in host or "apple.cn" in host:
            coords = None
            name = _first_qs(qs, "name")
            for k in ("coordinate", "ll", "daddr", "destination", "query", "q", "sll", "center"):
                val = _first_qs(qs, k)
                if not val:
                    continue
                m = _RAW_COORD_RE.match(val)
                if m:
                    coords = _valid_coord(m.group(1), m.group(2))
                    if not name and m.group(3):
                        name = m.group(3)
                    break
            if coords is None:
                dec_path = urllib.parse.unquote(parsed.path)
                pm = _GOOGLE_PIN_RE.search(dec_path) or _GOOGLE_AT_RE.search(dec_path)
                if pm:
                    coords = _valid_coord(pm.group(1), pm.group(2))
            if not name:
                place_m = re.search(r"/maps/place/([^/]+)", parsed.path)
                if place_m:
                    cand = urllib.parse.unquote_plus(place_m.group(1)).strip()
                    if cand and not _RAW_COORD_RE.match(cand):
                        name = cand
            if not name:
                q_val = _first_qs(qs, "q", "query", "address")
                if q_val and not _RAW_COORD_RE.match(q_val):
                    name = q_val
            if coords is not None:
                lat, lon = _to_gcj02(coords[0], coords[1], "wgs84", requested_sys)
                return {"name": _sanitize_label(name), "lat": round(lat, 6), "lon": round(lon, 6)}
            if name:
                return {"name": _sanitize_label(name)}

    return None


def geocode_place(
    query: str,
    city: Optional[str] = None,
    *,
    timeout_s: float = 6.0,
) -> Optional[Dict[str, Any]]:
    """Resolve a place name to GCJ-02 coordinates.

    Uses Amap Web API when ``AMAP_WEB_KEY`` is configured (native GCJ-02),
    falling back to OpenStreetMap Nominatim + WGS-84 -> GCJ-02 conversion.
    """
    clean_q = _sanitize_label(query, "")
    if not clean_q:
        return None
    clean_city = _sanitize_label(city, "") if city else ""

    amap_key = os.environ.get("AMAP_WEB_KEY", "").strip()
    if amap_key:
        try:
            params = {
                "key": amap_key,
                "keywords": clean_q,
                "offset": "1",
                "page": "1",
                "extensions": "base",
            }
            if clean_city:
                params["city"] = clean_city
            url = "https://restapi.amap.com/v3/place/text?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers={"User-Agent": "XPengMate/1.0"})
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            pois = data.get("pois") or []
            if pois and isinstance(pois[0], dict) and pois[0].get("location"):
                lon_s, lat_s = str(pois[0]["location"]).split(",", 1)
                coords = _valid_coord(lat_s, lon_s)
                if coords is not None:
                    return {
                        "name": _sanitize_label(pois[0].get("name") or clean_q),
                        "lat": round(coords[0], 6),
                        "lon": round(coords[1], 6),
                        "address": _sanitize_label(pois[0].get("address"), ""),
                        "geocoder": "amap",
                    }
        except Exception:
            pass

    # Fallback: OpenStreetMap Nominatim (WGS-84 -> GCJ-02)
    try:
        full_q = f"{clean_q} {clean_city}".strip() if (clean_city and clean_city not in clean_q) else clean_q
        params = {
            "q": full_q,
            "format": "json",
            "limit": "1",
            "accept-language": "zh-CN",
        }
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "XPengMate/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        if isinstance(items, list) and items:
            top = items[0]
            coords = _valid_coord(top.get("lat"), top.get("lon"))
            if coords is not None:
                glat, glon = wgs84_to_gcj02(coords[0], coords[1])
                return {
                    "name": clean_q,
                    "lat": round(glat, 6),
                    "lon": round(glon, 6),
                    "address": _sanitize_label(top.get("display_name"), ""),
                    "geocoder": "nominatim",
                }
    except Exception:
        pass
    return None


def _normalize_stop_item(
    item: Any,
    *,
    requested_sys: str,
    city: Optional[str],
    geocode_fn: Optional[GeocodeFn],
) -> Optional[Dict[str, Any]]:
    if isinstance(item, str):
        raw = item.strip()
        if not raw:
            return None
        url_m = _URL_RE.search(raw)
        if url_m:
            parsed = _parse_url_stop(url_m.group(0), requested_sys)
            if parsed is not None:
                if "lat" in parsed and "lon" in parsed:
                    return parsed
                item = parsed
            else:
                return None
        else:
            m = _RAW_COORD_RE.match(raw)
            if m:
                coords = _valid_coord(m.group(1), m.group(2))
                if coords is None:
                    return None
                lat, lon = _to_gcj02(coords[0], coords[1], "wgs84", requested_sys)
                return {
                    "name": _sanitize_label(m.group(3), "目的地"),
                    "lat": round(lat, 6),
                    "lon": round(lon, 6),
                }
            # Inline coordinates inside a descriptive line, e.g. "1. StopA (lat, lon)"
            im = _INLINE_COORD_RE.search(raw)
            if im:
                coords = _valid_coord(im.group(1), im.group(2))
                if coords is not None:
                    lat, lon = _to_gcj02(coords[0], coords[1], "wgs84", requested_sys)
                    label = (raw[: im.start()] + " " + raw[im.end() :]).strip(" ()（）[]【】-—,:：")
                    return {
                        "name": _sanitize_label(label, "目的地"),
                        "lat": round(lat, 6),
                        "lon": round(lon, 6),
                    }
            # Pure place name -> geocode
            place_name = _sanitize_label(_LINE_PREFIX_RE.sub("", raw), "")
            if not place_name:
                return None
            if geocode_fn is not None:
                geo = geocode_fn(place_name, city)
                if geo is not None:
                    return geo
            raise ValueError(f"无法解析地点坐标: {place_name}")

    if isinstance(item, Mapping):
        name = _sanitize_label(
            item.get("name") or item.get("poi") or item.get("label") or item.get("title"),
            "",
        )
        address = _sanitize_label(item.get("address"), "")
        item_city = _sanitize_label(item.get("city"), "") or city
        item_sys = str(item.get("coord_system") or requested_sys or "auto").strip().lower()
        coords = _valid_coord(
            item.get("lat") if item.get("lat") is not None else item.get("latitude"),
            item.get("lon") if item.get("lon") is not None else item.get("lng", item.get("longitude")),
        )
        if coords is not None:
            # Explicit structured JSON defaults to GCJ-02 unless marked wgs84
            detected = "gcj02" if item_sys == "auto" else item_sys
            lat, lon = _to_gcj02(coords[0], coords[1], detected, item_sys)
            out: Dict[str, Any] = {
                "name": name or "目的地",
                "lat": round(lat, 6),
                "lon": round(lon, 6),
            }
            if address:
                out["address"] = address
            return out
        url_val = item.get("url") or item.get("link")
        if isinstance(url_val, str) and url_val.strip():
            parsed = _parse_url_stop(url_val.strip(), item_sys)
            if parsed and "lat" in parsed and "lon" in parsed:
                if name:
                    parsed["name"] = name
                if address:
                    parsed["address"] = address
                return parsed
        query = name or address
        if query and geocode_fn is not None:
            geo = geocode_fn(query, item_city)
            if geo is not None:
                if name:
                    geo["name"] = name
                if address and not geo.get("address"):
                    geo["address"] = address
                return geo
        raise ValueError(f"站点缺少有效坐标且地理编码失败: {query or item}")

    return None


def _extract_stops_from_text(
    text: str,
    *,
    requested_sys: str,
    city: Optional[str],
    geocode_fn: Optional[GeocodeFn],
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Parse free-form Gemini itinerary text or map links into stops."""
    raw = text.strip()
    # 1) Embedded fenced JSON block inside a full Gemini response
    jm = _FENCED_JSON_RE.search(raw)
    if jm:
        try:
            obj = json.loads(jm.group(1))
            if isinstance(obj, dict):
                return obj, []
        except ValueError:
            pass

    # 2) Direct JSON object
    if raw.startswith("{") and raw.endswith("}"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj, []
        except ValueError:
            pass

    # 3) Single-line arrow chain, e.g. "武康大楼 -> 静安寺 -> 东方明珠"
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) == 1 and _ARROW_SPLIT_RE.search(lines[0]) and not _URL_RE.search(lines[0]):
        parts = [p.strip() for p in _ARROW_SPLIT_RE.split(lines[0]) if p.strip()]
        stops: List[Dict[str, Any]] = []
        for p in parts:
            st = _normalize_stop_item(p, requested_sys=requested_sys, city=city, geocode_fn=geocode_fn)
            if st:
                stops.append(st)
        return None, stops

    # 4) Multiple URLs embedded anywhere in text
    urls = _URL_RE.findall(raw)
    if len(urls) >= 2:
        stops = []
        for u in urls:
            st = _normalize_stop_item(u, requested_sys=requested_sys, city=city, geocode_fn=geocode_fn)
            if st:
                stops.append(st)
        if stops:
            return None, stops

    # 5) Multi-line itinerary (numbered/bulleted stops or coords)
    if len(lines) >= 2:
        stops = []
        for ln in lines:
            if ln.startswith("#"):
                continue
            cleaned = _LINE_PREFIX_RE.sub("", ln).strip()
            if not cleaned:
                continue
            # Drop parenthesized commentary after " - " or "：" if not a coordinate
            if not _URL_RE.search(cleaned) and not _INLINE_COORD_RE.search(cleaned):
                cleaned = re.split(r"\s+[—–-]{1,2}\s+|[：:]\s*(?=\S{6,})", cleaned, maxsplit=1)[0].strip()
            if not cleaned:
                continue
            st = _normalize_stop_item(cleaned, requested_sys=requested_sys, city=city, geocode_fn=geocode_fn)
            if st:
                stops.append(st)
        if stops:
            return None, stops

    # 6) Single destination line / URL / coord / place name
    st = _normalize_stop_item(raw, requested_sys=requested_sys, city=city, geocode_fn=geocode_fn)
    return None, ([st] if st else [])


def build_xpengmap_uri(cmd: Mapping[str, Any]) -> str:
    """Build a verified ``xpengmap://`` URI for ``com.xiaopeng.montecarlo``."""
    mode = str(cmd.get("mode") or "navi").strip().lower()
    if mode == "home":
        return "xpengmap://map/home"
    if mode == "company":
        return "xpengmap://map/company"
    if mode == "search":
        kw = _sanitize_label(cmd.get("keyword"), "超充站")
        cat = ""
        if "充" in kw or "电" in kw:
            cat = "0111"
        elif "停车" in kw:
            cat = "1509"
        elif "餐" in kw or "美食" in kw or "饭" in kw:
            cat = "05"
        data_s = json.dumps({"keyword": kw, "category": cat}, ensure_ascii=False, separators=(",", ":"))
        return "xpengmap://map/search/category?data=" + urllib.parse.quote(data_s, safe="")

    dest = cmd.get("dest")
    if not isinstance(dest, Mapping):
        raise ValueError("navi command missing dest")
    dest_obj: Dict[str, Any] = {
        "lat": round(float(dest["lat"]), 6),
        "lon": round(float(dest["lon"]), 6),
        "name": _sanitize_label(dest.get("name"), "目的地"),
    }
    if dest.get("address"):
        dest_obj["address"] = _sanitize_label(dest.get("address"), "")

    route_msg: Dict[str, Any] = {
        "dest": dest_obj,
        "isStartNaviImmediately": bool(cmd.get("start_immediately", False)),
        "route": True,
    }
    via_list = cmd.get("via")
    if isinstance(via_list, Sequence) and not isinstance(via_list, (str, bytes)):
        via_out = []
        for vp in via_list[:MAX_WAYPOINTS]:
            if not isinstance(vp, Mapping):
                continue
            item: Dict[str, Any] = {
                "lat": round(float(vp["lat"]), 6),
                "lon": round(float(vp["lon"]), 6),
                "name": _sanitize_label(vp.get("name"), "途经点"),
            }
            if vp.get("address"):
                item["address"] = _sanitize_label(vp.get("address"), "")
            via_out.append(item)
        if via_out:
            route_msg["via"] = via_out

    data_s = json.dumps(route_msg, ensure_ascii=False, separators=(",", ":"))
    return "xpengmap://map/navi?data=" + urllib.parse.quote(data_s, safe="")


def _format_cmd_summary(cmd: Mapping[str, Any]) -> str:
    mode = cmd.get("mode", "navi")
    if mode == "home":
        return "一键回家"
    if mode == "company":
        return "一键去公司"
    if mode == "search":
        return f"地图搜索「{cmd.get('keyword', '')}」"
    dest = cmd.get("dest") or {}
    via = cmd.get("via") or []
    parts = [str(v.get("name", "途经点")) for v in via] + [str(dest.get("name", "目的地"))]
    chain = " → ".join(parts)
    tag = "立即导航" if cmd.get("start_immediately") else "算路选线"
    title = cmd.get("title")
    prefix = f"{title} · " if title else ""
    return f"{prefix}{chain} ({tag})"


def parse_trip_payload(
    payload: Mapping[str, Any],
    *,
    geocode_fn: Optional[GeocodeFn] = geocode_place,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Normalize a single destination or multi-stop Gemini itinerary into a canonical nav command."""
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a JSON object")

    now = float(now_ts) if now_ts is not None else time.time()
    mode = str(payload.get("mode") or "").strip().lower()
    req_sys = str(payload.get("coord_system") or "auto").strip().lower()
    if req_sys not in ("auto", "wgs84", "gcj02"):
        raise ValueError(f"unsupported coord_system: {req_sys}")
    city = _sanitize_label(payload.get("city"), "") or None
    title = _sanitize_label(payload.get("title") or payload.get("trip_title"), "")
    start_imm = bool(
        payload.get("start_immediately", payload.get("isStartNaviImmediately", False))
    )
    ttl_raw = payload.get("ttl_sec", DEFAULT_NAV_TTL_S)
    try:
        ttl_sec = max(30, min(86400, int(ttl_raw)))
    except (TypeError, ValueError):
        ttl_sec = DEFAULT_NAV_TTL_S

    cmd_id = _sanitize_label(payload.get("cmd_id"), "") or f"nav-{int(now * 1000)}"

    # Preset shortcuts
    raw_text = str(payload.get("text") or payload.get("destination") or payload.get("stops_text") or "").strip()
    low_text = raw_text.lower()
    if mode == "home" or (not mode and low_text in ("home", "回家", "家")):
        cmd: Dict[str, Any] = {
            "cmd_id": cmd_id,
            "mode": "home",
            "name": "回家",
            "ts": int(now),
            "ttl_sec": ttl_sec,
        }
        cmd["xpengmap_uri"] = build_xpengmap_uri(cmd)
        cmd["summary"] = _format_cmd_summary(cmd)
        return cmd

    if mode in ("company", "work") or (not mode and low_text in ("company", "work", "去公司", "公司")):
        cmd = {
            "cmd_id": cmd_id,
            "mode": "company",
            "name": "去公司",
            "ts": int(now),
            "ttl_sec": ttl_sec,
        }
        cmd["xpengmap_uri"] = build_xpengmap_uri(cmd)
        cmd["summary"] = _format_cmd_summary(cmd)
        return cmd

    if mode == "search" or (
        not mode
        and (
            low_text.startswith("search:")
            or raw_text.startswith(("搜:", "搜索:", "搜：", "搜索："))
        )
    ):
        kw = str(payload.get("keyword") or "").strip()
        if not kw and raw_text:
            sep = max(raw_text.find(":"), raw_text.find("："))
            kw = raw_text[sep + 1 :].strip() if sep >= 0 else raw_text
        kw = _sanitize_label(kw, "")
        if not kw:
            raise ValueError("search mode requires keyword")
        cmd = {
            "cmd_id": cmd_id,
            "mode": "search",
            "keyword": kw,
            "name": f"搜索:{kw}",
            "ts": int(now),
            "ttl_sec": ttl_sec,
        }
        cmd["xpengmap_uri"] = build_xpengmap_uri(cmd)
        cmd["summary"] = _format_cmd_summary(cmd)
        return cmd

    # Unwrap embedded JSON from text if user pasted a Gemini response block
    work: Mapping[str, Any] = payload
    parsed_stops: List[Dict[str, Any]] = []
    if raw_text and not any(k in payload for k in ("stops", "dest", "lat")):
        embedded_obj, text_stops = _extract_stops_from_text(
            raw_text, requested_sys=req_sys, city=city, geocode_fn=geocode_fn
        )
        if embedded_obj is not None:
            merged = dict(payload)
            merged.pop("text", None)
            merged.pop("stops_text", None)
            for k, v in embedded_obj.items():
                if k not in merged or merged[k] in (None, "", []):
                    merged[k] = v
            return parse_trip_payload(merged, geocode_fn=geocode_fn, now_ts=now)
        parsed_stops = text_stops

    via_out: List[Dict[str, Any]] = []
    dest_out: Optional[Dict[str, Any]] = None

    if isinstance(work.get("stops"), Sequence) and not isinstance(work.get("stops"), (str, bytes)):
        resolved_stops = []
        for item in work["stops"]:
            st = _normalize_stop_item(item, requested_sys=req_sys, city=city, geocode_fn=geocode_fn)
            if st:
                resolved_stops.append(st)
        if not resolved_stops:
            raise ValueError("stops list is empty")
        via_out = resolved_stops[:-1][:MAX_WAYPOINTS]
        dest_out = resolved_stops[-1]
    elif work.get("dest") is not None:
        dest_out = _normalize_stop_item(work["dest"], requested_sys=req_sys, city=city, geocode_fn=geocode_fn)
        raw_via = work.get("via") if work.get("via") is not None else work.get("waypoints")
        if isinstance(raw_via, str) and raw_via.strip():
            _, via_out = _extract_stops_from_text(
                raw_via, requested_sys=req_sys, city=city, geocode_fn=geocode_fn
            )
        elif isinstance(raw_via, Sequence) and not isinstance(raw_via, (str, bytes)):
            for item in raw_via[:MAX_WAYPOINTS]:
                st = _normalize_stop_item(item, requested_sys=req_sys, city=city, geocode_fn=geocode_fn)
                if st:
                    via_out.append(st)
    elif work.get("lat") is not None and work.get("lon") is not None:
        dest_out = _normalize_stop_item(work, requested_sys=req_sys, city=city, geocode_fn=geocode_fn)
        raw_via = work.get("via") if work.get("via") is not None else work.get("waypoints")
        if isinstance(raw_via, str) and raw_via.strip():
            _, via_out = _extract_stops_from_text(
                raw_via, requested_sys=req_sys, city=city, geocode_fn=geocode_fn
            )
        elif isinstance(raw_via, Sequence) and not isinstance(raw_via, (str, bytes)):
            for item in raw_via[:MAX_WAYPOINTS]:
                st = _normalize_stop_item(item, requested_sys=req_sys, city=city, geocode_fn=geocode_fn)
                if st:
                    via_out.append(st)
    elif parsed_stops:
        via_out = parsed_stops[:-1][:MAX_WAYPOINTS]
        dest_out = parsed_stops[-1]
        # Also allow explicit waypoints alongside single destination text
        raw_via = work.get("via") if work.get("via") is not None else work.get("waypoints")
        if raw_via and not via_out:
            if isinstance(raw_via, str) and raw_via.strip():
                _, via_out = _extract_stops_from_text(
                    raw_via, requested_sys=req_sys, city=city, geocode_fn=geocode_fn
                )
            elif isinstance(raw_via, Sequence) and not isinstance(raw_via, (str, bytes)):
                for item in raw_via[:MAX_WAYPOINTS]:
                    st = _normalize_stop_item(item, requested_sys=req_sys, city=city, geocode_fn=geocode_fn)
                    if st:
                        via_out.append(st)

    if dest_out is None:
        raise ValueError("missing destination (provide stops, dest, lat/lon, or text)")

    # Override destination name if explicit name provided and only 1 stop
    explicit_name = _sanitize_label(work.get("name"), "")
    if explicit_name and not via_out and dest_out.get("name") in ("", "目的地"):
        dest_out["name"] = explicit_name

    cmd = {
        "cmd_id": cmd_id,
        "mode": "navi",
        "dest": dest_out,
        "via": via_out[:MAX_WAYPOINTS],
        "lat": dest_out["lat"],
        "lon": dest_out["lon"],
        "name": dest_out["name"],
        "coord_system": "gcj02",
        "start_immediately": start_imm,
        "ts": int(now),
        "ttl_sec": ttl_sec,
    }
    if title:
        cmd["title"] = title
    cmd["xpengmap_uri"] = build_xpengmap_uri(cmd)
    cmd["summary"] = _format_cmd_summary(cmd)
    return cmd


def _mqtt_publish_best_effort(topic: str, payload_obj: Mapping[str, Any], *, retain: bool = True) -> bool:
    """Zero-dependency stdlib MQTT 3.1.1 QoS0 publish to optional local broker."""
    host = os.environ.get("XPENG_NAV_MQTT_HOST", "").strip()
    if not host:
        return False
    try:
        port = int(os.environ.get("XPENG_NAV_MQTT_PORT", "1883"))
    except ValueError:
        port = 1883
    user = os.environ.get("XPENG_NAV_MQTT_USER", "").strip()
    passwd = os.environ.get("XPENG_NAV_MQTT_PASS", "")

    def _enc_str(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("!H", len(b)) + b

    def _enc_rem(n: int) -> bytes:
        out = bytearray()
        while True:
            d = n % 128
            n //= 128
            if n > 0:
                d |= 0x80
            out.append(d)
            if n == 0:
                break
        return bytes(out)

    try:
        flags = 0x02
        if user:
            flags |= 0x80
            if passwd:
                flags |= 0x40
        cid = f"xpengmate-nav-{int(time.time() * 1000) % 100000}"
        cbody = _enc_str("MQTT") + bytes([4, flags, 0, 15]) + _enc_str(cid)
        if user:
            cbody += _enc_str(user)
            if passwd:
                cbody += _enc_str(passwd)
        connect_pkt = b"\x10" + _enc_rem(len(cbody)) + cbody

        pbody = _enc_str(topic) + json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        pub_pkt = (b"\x31" if retain else b"\x30") + _enc_rem(len(pbody)) + pbody

        with socket.create_connection((host, port), timeout=1.5) as sock:
            sock.settimeout(1.5)
            sock.sendall(connect_pkt)
            ack = sock.recv(4)
            if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0x00:
                return False
            sock.sendall(pub_pkt)
            sock.sendall(b"\xE0\x00")
        return True
    except OSError:
        return False


class NavCommandQueue:
    """SQLite-backed remote navigation queue with instant Condition wake-up."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._cond = threading.Condition()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS nav_commands (
                    cmd_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    ttl_sec INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    title TEXT,
                    summary TEXT,
                    payload_json TEXT NOT NULL,
                    ack_ok INTEGER,
                    ack_detail TEXT,
                    acked_at REAL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_nav_commands_created ON nav_commands(created_at DESC)"
            )
            conn.commit()
        finally:
            conn.close()

    def enqueue(self, cmd: Mapping[str, Any], *, publish_mqtt: bool = True) -> Dict[str, Any]:
        cmd_id = str(cmd["cmd_id"])
        created_at = float(cmd.get("ts") or time.time())
        ttl_sec = int(cmd.get("ttl_sec") or DEFAULT_NAV_TTL_S)
        payload_str = json.dumps(dict(cmd), ensure_ascii=False)

        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO nav_commands
                    (cmd_id, created_at, ttl_sec, status, title, summary, payload_json, ack_ok, ack_detail, acked_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, NULL, NULL, NULL)
                """,
                (
                    cmd_id,
                    created_at,
                    ttl_sec,
                    str(cmd.get("title") or ""),
                    str(cmd.get("summary") or ""),
                    payload_str,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        with self._cond:
            self._cond.notify_all()

        mqtt_ok = False
        if publish_mqtt:
            mqtt_ok = _mqtt_publish_best_effort("xpeng/g6/cmd/nav", cmd, retain=True)
        return {
            "ok": True,
            "cmd_id": cmd_id,
            "summary": cmd.get("summary", ""),
            "mode": cmd.get("mode", "navi"),
            "dest": cmd.get("dest"),
            "via": cmd.get("via", []),
            "xpengmap_uri": cmd.get("xpengmap_uri", ""),
            "mqtt_published": mqtt_ok,
        }

    def _fetch_latest_pending(self, since_id: Optional[str], now: float) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT cmd_id, created_at, ttl_sec, payload_json
                FROM nav_commands
                WHERE status = 'pending'
                ORDER BY created_at DESC
                LIMIT 5
                """
            ).fetchall()
        finally:
            conn.close()

        for row in rows:
            age = now - float(row["created_at"])
            if age > float(row["ttl_sec"]):
                continue
            if since_id and str(row["cmd_id"]) == since_id:
                continue
            try:
                return json.loads(row["payload_json"])
            except ValueError:
                continue
        return None

    def wait_pending(
        self,
        *,
        since_id: Optional[str] = None,
        wait_s: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        wait_cap = max(0.0, min(25.0, float(wait_s)))
        deadline = time.monotonic() + wait_cap

        cmd = self._fetch_latest_pending(since_id, time.time())
        if cmd is not None or wait_cap <= 0.0:
            return cmd

        with self._cond:
            while True:
                cmd = self._fetch_latest_pending(since_id, time.time())
                if cmd is not None:
                    return cmd
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None
                self._cond.wait(timeout=min(rem, 5.0))

    def ack(
        self,
        cmd_id: str,
        *,
        ok: bool,
        detail: str = "",
        publish_mqtt: bool = True,
    ) -> Dict[str, Any]:
        cid = _sanitize_label(cmd_id, "")
        if not cid:
            raise ValueError("cmd_id is required")
        now = time.time()
        clean_detail = _sanitize_label(detail, "ok" if ok else "failed")
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                UPDATE nav_commands
                SET status = ?, ack_ok = ?, ack_detail = ?, acked_at = ?
                WHERE cmd_id = ?
                """,
                ("acked" if ok else "failed", 1 if ok else 0, clean_detail, now, cid),
            )
            conn.commit()
            updated = cur.rowcount > 0
        finally:
            conn.close()

        if publish_mqtt:
            _mqtt_publish_best_effort(
                "xpeng/g6/cmd/nav/ack",
                {"cmd_id": cid, "ok": bool(ok), "detail": clean_detail, "ts": int(now)},
                retain=True,
            )
        return {"ok": True, "cmd_id": cid, "updated": updated, "acked_at": int(now)}

    def latest(self, *, limit: int = 10) -> List[Dict[str, Any]]:
        lim = max(1, min(50, int(limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT cmd_id, created_at, ttl_sec, status, title, summary,
                       payload_json, ack_ok, ack_detail, acked_at
                FROM nav_commands
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        finally:
            conn.close()

        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                p = json.loads(r["payload_json"])
            except ValueError:
                p = {}
            out.append(
                {
                    "cmd_id": r["cmd_id"],
                    "created_at": r["created_at"],
                    "ttl_sec": r["ttl_sec"],
                    "status": r["status"],
                    "title": r["title"],
                    "summary": r["summary"],
                    "mode": p.get("mode", "navi"),
                    "dest": p.get("dest"),
                    "via": p.get("via", []),
                    "ack_ok": None if r["ack_ok"] is None else bool(r["ack_ok"]),
                    "ack_detail": r["ack_detail"],
                    "acked_at": r["acked_at"],
                }
            )
        return out


_GEM_PROMPT = (
    "你是我的小鹏 G6 自驾行程规划助手。规划行程时请遵守：\n"
    "1. 先用简洁中文给出路线建议、时间分配与停车/补能提示。\n"
    "2. 每次规划结尾必须附带一个 JSON 代码块，包含顺序站点 stops（支持多途经点 + 最终目的地），格式严格如下：\n"
    "```json\n"
    "{\n"
    '  "title": "行程标题",\n'
    '  "city": "城市名",\n'
    '  "start_immediately": false,\n'
    '  "stops": [\n'
    '    {"name": "第一站准确POI名称", "address": "区/街道"},\n'
    '    {"name": "第二站准确POI名称", "address": "区/街道"},\n'
    '    {"name": "终点准确POI名称", "address": "区/街道"}\n'
    "  ]\n"
    "}\n"
    "```\n"
    "3. 站点 name 请使用高德地图能精准检索到的官方地标全称（不要凭记忆编造经纬度，车端中继会自动做精准地理编码并转 GCJ-02）。"
)


def render_nav_sender_html() -> str:
    """Render a zero-secret, mobile-first Send-to-Car itinerary web page."""
    gem_json = json.dumps(_GEM_PROMPT, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>G6 行程下发 · 小鹏原厂高德地图</title>
<style>
  :root {{ --bg:#0b1120; --card:#131c31; --bd:#24324d; --txt:#e2e8f0; --sub:#94a3b8; --acc:#10b981; --sky:#38bdf8; --err:#f87171; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:16px; background:var(--bg); color:var(--txt); font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",sans-serif; }}
  .wrap {{ max-width:680px; margin:0 auto; }}
  h1 {{ font-size:20px; margin:0 0 6px; color:var(--sky); }}
  .sub {{ font-size:13px; color:var(--sub); margin:0 0 14px; line-height:1.5; }}
  .card {{ background:var(--card); border:1px solid var(--bd); border-radius:14px; padding:14px; margin-bottom:12px; }}
  label {{ display:block; font-size:12px; color:var(--sub); margin:0 0 6px; }}
  input, textarea {{ width:100%; background:#0a0f1d; color:var(--txt); border:1px solid var(--bd); border-radius:10px; padding:10px 12px; font-size:14px; outline:none; }}
  textarea {{ min-height:130px; resize:vertical; line-height:1.5; }}
  .row {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:10px; }}
  .row > input {{ flex:1; min-width:140px; }}
  button {{ border:0; border-radius:10px; padding:11px 16px; font-size:14px; font-weight:600; cursor:pointer; color:#fff; background:#1e293b; }}
  button.primary {{ background:var(--acc); flex:1; }}
  button.sky {{ background:#0284c7; }}
  .chk {{ display:flex; align-items:center; gap:8px; font-size:13px; color:var(--txt); margin-top:10px; }}
  .chk input {{ width:auto; }}
  .status {{ font-size:13px; margin-top:10px; white-space:pre-wrap; line-height:1.5; }}
  .ok {{ color:var(--acc); }} .err {{ color:var(--err); }}
  .hist-item {{ border-top:1px solid var(--bd); padding:8px 0; font-size:13px; }}
  .hist-item:first-child {{ border-top:0; }}
  .badge {{ display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; margin-right:6px; background:#1e293b; }}
  .badge.acked {{ background:#065f46; color:#a7f3d0; }}
  .badge.pending {{ background:#1e3a8a; color:#bfdbfe; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>🧭 Gemini 行程下发 → 小鹏 G6 原厂高德地图</h1>
  <p class="sub">直接粘贴 Gemini 生成的行程（整段回复 / JSON / 逐行地名 / 箭头串联 / 高德·苹果·谷歌地图链接），自动地理编码转 GCJ-02 并通过 4G/Wi-Fi 下发到车机多途经点算路。</p>

  <div class="card">
    <label for="tok">访问令牌（Bearer Token，仅保存在本机浏览器）</label>
    <input id="tok" type="password" placeholder="粘贴 XPENG_INGEST_TOKEN">
  </div>

  <div class="card">
    <label for="dest">行程内容或地图链接</label>
    <textarea id="dest" placeholder="示例 1：武康大楼 -> 静安寺 -> 东方明珠&#10;示例 2：直接粘贴 Gemini 回复里的整段文字或 JSON 代码块&#10;示例 3：粘贴高德 / Apple Maps / Google Maps 分享链接"></textarea>
    <div class="row">
      <input id="city" type="text" placeholder="城市限定（可选，如 上海 / 杭州，提高地名精度）">
      <input id="title" type="text" placeholder="行程标题（可选）">
    </div>
    <label class="chk"><input id="imm" type="checkbox"> 下发后跳过选路线，直接开始导航</label>
    <div class="row">
      <button class="primary" id="btnSend">🚀 发送到 G6 车机导航</button>
      <button id="btnCopyGem">📋 复制 Gemini Gem 提示词</button>
    </div>
    <div class="row">
      <button id="btnHome">🏠 回家</button>
      <button id="btnCompany">🏢 去公司</button>
      <button class="sky" id="btnCharger">⚡ 附近超充</button>
    </div>
    <div id="status" class="status"></div>
  </div>

  <div class="card">
    <div class="row" style="margin-top:0;justify-content:space-between;">
      <strong style="font-size:14px;">最近下发与车机回执</strong>
      <button id="btnRefresh" style="padding:6px 12px;font-size:12px;">刷新</button>
    </div>
    <div id="hist" class="sub" style="margin-top:8px;">输入 Token 后点击刷新查看</div>
  </div>
</div>
<script>
const GEM_PROMPT = {gem_json};
const $ = id => document.getElementById(id);
$('tok').value = localStorage.getItem('xp_nav_token') || '';
$('tok').addEventListener('change', () => localStorage.setItem('xp_nav_token', $('tok').value.trim()));

function setStatus(msg, ok) {{
  const el = $('status');
  el.textContent = msg;
  el.className = 'status ' + (ok ? 'ok' : 'err');
}}

async function api(path, opts) {{
  const tok = $('tok').value.trim();
  if (!tok) throw new Error('请先填写访问令牌 (XPENG_INGEST_TOKEN)');
  localStorage.setItem('xp_nav_token', tok);
  const headers = Object.assign({{'Authorization': 'Bearer ' + tok}}, (opts && opts.headers) || {{}});
  const resp = await fetch(path, Object.assign({{}}, opts, {{headers}}));
  const data = await resp.json().catch(() => ({{}}));
  if (!resp.ok) throw new Error(data.detail || data.error || ('HTTP ' + resp.status));
  return data;
}}

async function sendPayload(payload) {{
  setStatus('正在解析行程并地理编码...', true);
  try {{
    const res = await api('/api/nav/send', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify(payload),
    }});
    setStatus('✓ 已下发到车机队列：' + (res.summary || res.cmd_id) + (res.mqtt_published ? '（含局域网 MQTT 即时推送）' : '（等待车机 4G 长轮询拉取）'), true);
    loadHistory();
  }} catch (e) {{
    setStatus('✗ 发送失败：' + e.message, false);
  }}
}}

async function loadHistory() {{
  try {{
    const res = await api('/api/nav/latest?limit=8', {{method: 'GET'}});
    const items = res.items || [];
    if (!items.length) {{ $('hist').textContent = '暂无下发记录'; return; }}
    $('hist').innerHTML = '';
    for (const it of items) {{
      const d = document.createElement('div');
      d.className = 'hist-item';
      const b = document.createElement('span');
      b.className = 'badge ' + (it.status === 'acked' ? 'acked' : 'pending');
      b.textContent = it.status === 'acked' ? '车机已执行' : '待车机接收';
      const t = document.createElement('span');
      t.textContent = (it.summary || it.cmd_id) + (it.ack_detail ? (' · 回执: ' + it.ack_detail) : '');
      d.appendChild(b); d.appendChild(t);
      $('hist').appendChild(d);
    }}
  }} catch (e) {{
    $('hist').textContent = '读取记录失败：' + e.message;
  }}
}}

$('btnSend').onclick = () => {{
  const text = $('dest').value.trim();
  if (!text) {{ setStatus('请先粘贴行程或目的地', false); return; }}
  sendPayload({{
    text,
    city: $('city').value.trim(),
    title: $('title').value.trim(),
    start_immediately: $('imm').checked,
  }});
}};
$('btnHome').onclick = () => sendPayload({{mode: 'home'}});
$('btnCompany').onclick = () => sendPayload({{mode: 'company'}});
$('btnCharger').onclick = () => sendPayload({{mode: 'search', keyword: '超充站'}});
$('btnRefresh').onclick = loadHistory;
$('btnCopyGem').onclick = async () => {{
  try {{
    await navigator.clipboard.writeText(GEM_PROMPT);
    setStatus('✓ 已复制 Gemini Gem 系统提示词，可直接粘贴到 Gemini -> Gem 指令中', true);
  }} catch (_) {{
    prompt('复制下方 Gemini Gem 提示词：', GEM_PROMPT);
  }}
}};
if ($('tok').value) loadHistory();
</script>
</body>
</html>
"""

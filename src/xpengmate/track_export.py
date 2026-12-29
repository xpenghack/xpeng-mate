"""Trip GPS track exporters (GPX 1.1, KML 2.2, GeoJSON RFC 7946).

Reads ``trips`` and ``trip_track_points`` strictly through :class:`Database`
public methods (:meth:`Database.trips` and :meth:`Database.aggregate`), using
only the Python standard library. Coordinates follow the database schema
convention ``x = longitude`` and ``y = latitude``; non-finite or out-of-range
coordinates are skipped so generated XML/GeoJSON stays standards-compliant.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from xml.sax.saxutils import escape as xml_escape

from .export import EXPORT_ROW_LIMIT, UNIT_MS, iso_utc
from .storage import Database

__all__ = [
    "fetch_trip_tracks",
    "build_geojson_from_tracks",
    "render_gpx_from_tracks",
    "render_kml_from_tracks",
    "build_trips_geojson",
    "render_trips_gpx",
    "render_trips_kml",
    "write_text_atomic",
]


def _xml_safe(text: str) -> str:
    """Strip XML 1.0 illegal control characters before XML escaping."""
    cleaned = "".join(
        ch for ch in text
        if ch in ("\t", "\n", "\r") or (ord(ch) >= 0x20 and ord(ch) != 0xFFFE and ord(ch) != 0xFFFF)
    )
    return xml_escape(cleaned)


def _valid_lon_lat(x: Any, y: Any) -> Optional[Tuple[float, float]]:
    if x is None or y is None:
        return None
    try:
        lon = float(x)
        lat = float(y)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lon) and math.isfinite(lat)):
        return None
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        return None
    return lon, lat


def _trip_label(trip: Dict[str, Any]) -> str:
    start = trip.get("start_location") or ""
    end = trip.get("end_location") or ""
    if start and end:
        return f"Trip #{trip['trip_id']}: {start} -> {end}"
    ts = trip.get("start_time") or ""
    if ts:
        return f"Trip #{trip['trip_id']} ({ts})"
    return f"Trip #{trip['trip_id']}"


def fetch_trip_tracks(
    db: Database,
    vin: str,
    *,
    trip_id: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    limit: int = EXPORT_ROW_LIMIT,
) -> List[Dict[str, Any]]:
    """Return trips for ``vin`` enriched with validated ``(lon, lat)`` points."""
    if start is not None and end is not None and start > end:
        raise ValueError(
            f"fetch_trip_tracks({vin!r}): start={start} is after end={end}"
        )

    windowed = start is not None or end is not None
    if trip_id is not None:
        rows = db.aggregate(
            "SELECT * FROM trips WHERE vin=? AND trip_id=?",
            (vin, int(trip_id)),
        ).fetchall()
    else:
        rows = db.trips(vin, limit=max(1, int(limit)))
    out: List[Dict[str, Any]] = []
    for row in rows:
        tid = int(row["trip_id"])
        start_ms = row["start_ts_ms"]
        if start_ms is None:
            if windowed:
                continue
        else:
            if start is not None and start_ms < start:
                continue
            if end is not None and start_ms > end:
                continue

        pts: List[Tuple[float, float]] = []
        for pt in db.aggregate(
            "SELECT x, y FROM trip_track_points "
            "WHERE vin=? AND trip_id=? ORDER BY seq ASC",
            (vin, tid),
        ).fetchall():
            pair = _valid_lon_lat(pt["x"], pt["y"])
            if pair is not None:
                pts.append(pair)

        out.append(
            {
                "vin": vin,
                "trip_id": tid,
                "start_time": iso_utc(start_ms, unit=UNIT_MS),
                "end_time": iso_utc(row["end_ts_ms"], unit=UNIT_MS),
                "duration_ms": row["duration_ms"],
                "distance": row["distance"],
                "assisted_distance": row["assisted_distance"],
                "avg_speed": row["avg_speed"],
                "max_speed": row["max_speed"],
                "energy_per_distance": row["energy_per_distance"],
                "start_location": row["start_location"],
                "end_location": row["end_location"],
                "points": pts,
            }
        )
    return out


def _trips_from_targets(
    db: Database,
    vins: Sequence[str],
    *,
    trip_id: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    limit: int = EXPORT_ROW_LIMIT,
) -> List[Dict[str, Any]]:
    combined: List[Dict[str, Any]] = []
    for vin in vins:
        combined.extend(
            fetch_trip_tracks(
                db, vin, trip_id=trip_id, start=start, end=end, limit=limit
            )
        )
    return combined


def build_geojson_from_tracks(tracks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Build an RFC 7946 GeoJSON ``FeatureCollection`` from pre-fetched tracks."""
    features: List[Dict[str, Any]] = []
    for tr in tracks:
        pts: List[Tuple[float, float]] = tr["points"]
        if not pts:
            continue
        if len(pts) == 1:
            geom: Dict[str, Any] = {
                "type": "Point",
                "coordinates": [pts[0][0], pts[0][1]],
            }
        else:
            geom = {
                "type": "LineString",
                "coordinates": [[lon, lat] for lon, lat in pts],
            }
        features.append(
            {
                "type": "Feature",
                "id": tr["trip_id"],
                "geometry": geom,
                "properties": {
                    "trip_id": tr["trip_id"],
                    "name": _trip_label(tr),
                    "start_time": tr["start_time"],
                    "end_time": tr["end_time"],
                    "duration_ms": tr["duration_ms"],
                    "distance": tr["distance"],
                    "assisted_distance": tr["assisted_distance"],
                    "avg_speed": tr["avg_speed"],
                    "max_speed": tr["max_speed"],
                    "energy_per_distance": tr["energy_per_distance"],
                    "start_location": tr["start_location"],
                    "end_location": tr["end_location"],
                    "point_count": len(pts),
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def build_trips_geojson(
    db: Database,
    vin: Union[str, Sequence[str]],
    *,
    trip_id: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    limit: int = EXPORT_ROW_LIMIT,
) -> Dict[str, Any]:
    """Build an RFC 7946 GeoJSON ``FeatureCollection`` of trip tracks."""
    vins = [vin] if isinstance(vin, str) else list(vin)
    tracks = _trips_from_targets(
        db, vins, trip_id=trip_id, start=start, end=end, limit=limit
    )
    return build_geojson_from_tracks(tracks)


def render_gpx_from_tracks(tracks: Sequence[Dict[str, Any]]) -> str:
    """Render pre-fetched trip tracks as a GPX 1.1 XML document."""
    lines: List[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="XPengMate" '
        'xmlns="http://www.topografix.com/GPX/1/1">',
        "  <metadata>",
        "    <name>XPengMate Trip Tracks</name>",
        "  </metadata>",
    ]
    for tr in tracks:
        pts: List[Tuple[float, float]] = tr["points"]
        if not pts:
            continue
        name = _xml_safe(_trip_label(tr))
        desc_parts = []
        if tr.get("distance") is not None:
            desc_parts.append(f"distance={tr['distance']}")
        if tr.get("avg_speed") is not None:
            desc_parts.append(f"avg_speed={tr['avg_speed']}")
        if tr.get("energy_per_distance") is not None:
            desc_parts.append(f"energy={tr['energy_per_distance']}")
        desc = _xml_safe(", ".join(desc_parts))
        lines.append("  <trk>")
        lines.append(f"    <name>{name}</name>")
        if desc:
            lines.append(f"    <desc>{desc}</desc>")
        lines.append("    <trkseg>")
        for lon, lat in pts:
            lines.append(f'      <trkpt lat="{lat:.6f}" lon="{lon:.6f}"/>')
        lines.append("    </trkseg>")
        lines.append("  </trk>")
    lines.append("</gpx>")
    return "\n".join(lines) + "\n"


def render_trips_gpx(
    db: Database,
    vin: Union[str, Sequence[str]],
    *,
    trip_id: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    limit: int = EXPORT_ROW_LIMIT,
) -> str:
    """Render trip tracks as a GPX 1.1 XML document."""
    vins = [vin] if isinstance(vin, str) else list(vin)
    tracks = _trips_from_targets(
        db, vins, trip_id=trip_id, start=start, end=end, limit=limit
    )
    return render_gpx_from_tracks(tracks)


def render_kml_from_tracks(tracks: Sequence[Dict[str, Any]]) -> str:
    """Render pre-fetched trip tracks as a KML 2.2 XML document."""
    lines: List[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2">',
        "  <Document>",
        "    <name>XPengMate Trip Tracks</name>",
        '    <Style id="xpengTrack">',
        "      <LineStyle>",
        "        <color>fff8bd38</color>",
        "        <width>3</width>",
        "      </LineStyle>",
        "    </Style>",
    ]
    for tr in tracks:
        pts: List[Tuple[float, float]] = tr["points"]
        if not pts:
            continue
        name = _xml_safe(_trip_label(tr))
        coords = " ".join(f"{lon:.6f},{lat:.6f},0" for lon, lat in pts)
        lines.append("    <Placemark>")
        lines.append(f"      <name>{name}</name>")
        lines.append("      <styleUrl>#xpengTrack</styleUrl>")
        if len(pts) == 1:
            lines.append("      <Point>")
            lines.append(f"        <coordinates>{coords}</coordinates>")
            lines.append("      </Point>")
        else:
            lines.append("      <LineString>")
            lines.append("        <tessellate>1</tessellate>")
            lines.append(f"        <coordinates>{coords}</coordinates>")
            lines.append("      </LineString>")
        lines.append("    </Placemark>")
    lines.append("  </Document>")
    lines.append("</kml>")
    return "\n".join(lines) + "\n"


def render_trips_kml(
    db: Database,
    vin: Union[str, Sequence[str]],
    *,
    trip_id: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    limit: int = EXPORT_ROW_LIMIT,
) -> str:
    """Render trip tracks as a KML 2.2 XML document."""
    vins = [vin] if isinstance(vin, str) else list(vin)
    tracks = _trips_from_targets(
        db, vins, trip_id=trip_id, start=start, end=end, limit=limit
    )
    return render_kml_from_tracks(tracks)


def write_text_atomic(content: str, path: Union[str, Path]) -> Path:
    """Atomically write UTF-8 text to ``path`` via sibling temporary file."""
    target = Path(path)
    if str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=target.name + ".",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def write_geojson_atomic(payload: Dict[str, Any], path: Union[str, Path]) -> Path:
    """Atomically write a GeoJSON FeatureCollection to ``path``."""
    return write_text_atomic(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        path,
    )

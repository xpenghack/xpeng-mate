"""Trip efficiency, assisted-driving, and recurring-route analytics.

Reads ``trips`` and ``trip_track_points`` strictly through :class:`Database`
public methods (:meth:`Database.vehicles` and :meth:`Database.aggregate`),
using only the Python standard library (>= 3.9).

Unit honesty (inherited from :mod:`xpengmate.stats`): server telemetry units
for distance, speed, duration, and ``avgEnergyPowerByDistance`` remain
``"unconfirmed"`` until calibrated against live captures. Distance-weighted
ratios and cross-bucket comparisons remain valid trends regardless of scale.

Privacy boundary (risk register R12): :func:`cluster_recurring_routes` and
:func:`build_trip_analytics_summary` default to ``redact=True``, emitting
anonymised ``Route #1`` / ``Route #2`` corridor labels with zero raw
coordinates or street addresses, and masking VINs before rendering HTML.
"""

from __future__ import annotations

import html
import math
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .geofence import EARTH_RADIUS_M
from .storage import Database

__all__ = [
    "SPEED_BUCKETS",
    "UNKNOWN_UNIT",
    "UNIT_CAVEAT",
    "compute_speed_efficiency_buckets",
    "compute_assisted_driving_breakdown",
    "cluster_recurring_routes",
    "build_trip_analytics_summary",
    "render_trip_analytics_html",
]

UNKNOWN_UNIT = "unconfirmed"
UNIT_CAVEAT = (
    "server units are unconfirmed until calibrated against live captures; "
    "treat speed-bucket and corridor metrics as relative trends"
)

#: Canonical ``(label, lower_inclusive, upper_exclusive)`` speed brackets.
SPEED_BUCKETS: Tuple[Tuple[str, float, Optional[float]], ...] = (
    ("<30", 0.0, 30.0),
    ("30-60", 30.0, 60.0),
    ("60-90", 60.0, 90.0),
    ("90-120", 90.0, 120.0),
    ("120+", 120.0, None),
)

_ASSISTED_HIGH_THRESHOLD = 0.5
_TOP_ASSISTED_LIMIT = 5
_FETCH_BATCH_SIZE = 2048


def _iter_cursor_rows(cursor: Any, batch_size: int = _FETCH_BATCH_SIZE) -> Iterable[Any]:
    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            break
        yield from batch


def _mask_vin(vin: Optional[str]) -> str:
    if not vin:
        return "UNKNOWN"
    if len(vin) <= 8:
        return "***"
    return f"{vin[:4]}***{vin[-4:]}"


def _num(value: Any) -> Optional[float]:
    """Lenient finite float coercion; rejects booleans and non-finite values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _positive(value: Any) -> Optional[float]:
    number = _num(value)
    return number if number is not None and number > 0.0 else None


def _non_negative(value: Any) -> Optional[float]:
    number = _num(value)
    return number if number is not None and number >= 0.0 else None


def _safe_mul(a: float, b: float) -> Optional[float]:
    prod = a * b
    return prod if math.isfinite(prod) else None


def _safe_div(num: float, den: float, decimals: int) -> Optional[float]:
    if not (math.isfinite(num) and math.isfinite(den)) or den <= 0.0:
        return None
    val = num / den
    return round(val, decimals) if math.isfinite(val) else None


def _safe_fsum(values: Sequence[float]) -> Optional[float]:
    try:
        total = math.fsum(values)
    except OverflowError:
        return None
    return total if math.isfinite(total) else None


def _safe_mean(values: Sequence[float], decimals: int) -> Optional[float]:
    if not values:
        return None
    total = _safe_fsum(values)
    if total is not None:
        return _safe_div(total, float(len(values)), decimals)
    n = float(len(values))
    scaled = _safe_fsum([v / n for v in values])
    return round(scaled, decimals) if scaled is not None else None


def _haversine_coords_m(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> float:
    """Great-circle distance in metres between two WGS84 coordinate pairs."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lon2 - lon1)
    sin_dphi = math.sin(d_phi * 0.5)
    sin_dlam = math.sin(d_lambda * 0.5)
    a = sin_dphi * sin_dphi + math.cos(phi1) * math.cos(phi2) * sin_dlam * sin_dlam
    if a <= 0.0:
        return 0.0
    if a >= 1.0:
        return math.pi * EARTH_RADIUS_M
    return 2.0 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _bucket_index_for_speed(speed: float) -> int:
    for idx, (_label, low, high) in enumerate(SPEED_BUCKETS):
        if high is None:
            if speed >= low:
                return idx
        elif low <= speed < high:
            return idx
    return len(SPEED_BUCKETS) - 1


def _resolve_vin(db: Database, vin: Optional[str]) -> Optional[str]:
    if vin:
        return vin
    vehicles = db.vehicles()
    if vehicles:
        return str(vehicles[0]["vin"])
    row = db.aggregate(
        "SELECT DISTINCT vin FROM trips ORDER BY vin LIMIT 1"
    ).fetchone()
    return str(row["vin"]) if row is not None and row["vin"] else None


def _empty_speed_buckets(vin: Optional[str]) -> Dict[str, Any]:
    return {
        "vin": vin,
        "total_trips": 0,
        "bucketed_trips": 0,
        "unbucketed_trips": 0,
        "best_efficiency_bucket": None,
        "buckets": [
            {
                "bucket": label,
                "min_speed": low,
                "max_speed": high,
                "trip_count": 0,
                "total_distance": 0.0,
                "weighted_energy_per_distance": None,
                "unweighted_energy_per_distance": None,
                "energy_trip_count": 0,
                "avg_assisted_share": None,
                "assisted_trip_count": 0,
            }
            for label, low, high in SPEED_BUCKETS
        ],
        "speed_unit": UNKNOWN_UNIT,
        "distance_unit": UNKNOWN_UNIT,
        "energy_unit": UNKNOWN_UNIT,
        "unit_caveat": UNIT_CAVEAT,
    }


def _compute_speed_efficiency_from_rows(
    vin: str, rows: Iterable[Any]
) -> Dict[str, Any]:
    acc: List[Dict[str, Any]] = [
        {
            "bucket": label,
            "min_speed": low,
            "max_speed": high,
            "trip_count": 0,
            "total_distance": 0.0,
            "weighted_e_num": 0.0,
            "weighted_e_den": 0.0,
            "energy_values": [],
            "energy_trip_count": 0,
            "assisted_num": 0.0,
            "assisted_den": 0.0,
            "assisted_trip_count": 0,
        }
        for label, low, high in SPEED_BUCKETS
    ]

    total_trips = 0
    bucketed_trips = 0
    unbucketed_trips = 0

    for row in rows:
        total_trips += 1
        speed = _non_negative(row["avg_speed"])
        if speed is None:
            unbucketed_trips += 1
            continue
        bucketed_trips += 1
        b = acc[_bucket_index_for_speed(speed)]
        b["trip_count"] += 1

        dist = _positive(row["distance"])
        if dist is not None and math.isfinite(b["total_distance"] + dist):
            b["total_distance"] += dist

        energy = _num(row["energy_per_distance"])
        if energy is not None and dist is not None:
            prod = _safe_mul(energy, dist)
            if (
                prod is not None
                and math.isfinite(b["weighted_e_num"] + prod)
                and math.isfinite(b["weighted_e_den"] + dist)
            ):
                b["weighted_e_num"] += prod
                b["weighted_e_den"] += dist
                b["energy_values"].append(energy)
                b["energy_trip_count"] += 1

        assisted = _non_negative(row["assisted_distance"])
        if assisted is not None and dist is not None:
            clamped_assisted = min(assisted, dist)
            if (
                math.isfinite(b["assisted_num"] + clamped_assisted)
                and math.isfinite(b["assisted_den"] + dist)
            ):
                b["assisted_num"] += clamped_assisted
                b["assisted_den"] += dist
                b["assisted_trip_count"] += 1

    buckets_out: List[Dict[str, Any]] = []
    best_bucket: Optional[str] = None
    best_consumption: Optional[float] = None

    for b in acc:
        weighted_e = _safe_div(b["weighted_e_num"], b["weighted_e_den"], 4)
        unweighted_e = _safe_mean(b["energy_values"], 4)
        avg_assisted_share = _safe_div(b["assisted_num"], b["assisted_den"], 4)
        if avg_assisted_share is not None:
            avg_assisted_share = min(1.0, avg_assisted_share)
        if weighted_e is not None:
            if best_consumption is None or weighted_e < best_consumption:
                best_consumption = weighted_e
                best_bucket = b["bucket"]

        buckets_out.append(
            {
                "bucket": b["bucket"],
                "min_speed": b["min_speed"],
                "max_speed": b["max_speed"],
                "trip_count": b["trip_count"],
                "total_distance": round(b["total_distance"], 2),
                "weighted_energy_per_distance": weighted_e,
                "unweighted_energy_per_distance": unweighted_e,
                "energy_trip_count": b["energy_trip_count"],
                "avg_assisted_share": avg_assisted_share,
                "assisted_trip_count": b["assisted_trip_count"],
            }
        )

    return {
        "vin": vin,
        "total_trips": total_trips,
        "bucketed_trips": bucketed_trips,
        "unbucketed_trips": unbucketed_trips,
        "best_efficiency_bucket": best_bucket,
        "buckets": buckets_out,
        "speed_unit": UNKNOWN_UNIT,
        "distance_unit": UNKNOWN_UNIT,
        "energy_unit": UNKNOWN_UNIT,
        "unit_caveat": UNIT_CAVEAT,
    }


def compute_speed_efficiency_buckets(db: Database, vin: str) -> Dict[str, Any]:
    """Group trips for ``vin`` into ``avg_speed`` brackets and compute efficiency.

    Buckets follow half-open intervals ``<30``, ``30-60``, ``60-90``,
    ``90-120``, and ``120+``. Trips with missing, negative, or non-finite
    ``avg_speed`` are counted in ``unbucketed_trips`` rather than silently
    mapped to ``<30``.
    """
    cursor = db.aggregate(
        "SELECT trip_id, distance, assisted_distance, avg_speed, "
        "energy_per_distance "
        "FROM trips WHERE vin=? "
        "ORDER BY start_ts_ms DESC, trip_id DESC",
        (vin,),
    )
    return _compute_speed_efficiency_from_rows(vin, _iter_cursor_rows(cursor))


def _new_assisted_group() -> Dict[str, Any]:
    return {
        "trip_count": 0,
        "total_distance": 0.0,
        "assisted_distance": 0.0,
        "speed_num": 0.0,
        "speed_den": 0.0,
        "energy_num": 0.0,
        "energy_den": 0.0,
        "energy_values": [],
    }


def _finalise_assisted_group(group: Dict[str, Any]) -> Dict[str, Any]:
    total_dist = group["total_distance"]
    assisted_dist = group["assisted_distance"]
    assisted_share = _safe_div(assisted_dist, total_dist, 4)
    if assisted_share is not None:
        assisted_share = min(1.0, assisted_share)
    avg_speed = _safe_div(group["speed_num"], group["speed_den"], 2)
    weighted_consumption = _safe_div(group["energy_num"], group["energy_den"], 4)
    unweighted_consumption = _safe_mean(group["energy_values"], 4)
    return {
        "trip_count": group["trip_count"],
        "total_distance": round(total_dist, 2),
        "assisted_distance": round(assisted_dist, 2),
        "assisted_share": assisted_share,
        "avg_speed": avg_speed,
        "weighted_consumption": weighted_consumption,
        "unweighted_consumption": unweighted_consumption,
    }


def _empty_assisted_breakdown(vin: Optional[str]) -> Dict[str, Any]:
    empty_group = _finalise_assisted_group(_new_assisted_group())
    return {
        "vin": vin,
        "threshold": _ASSISTED_HIGH_THRESHOLD,
        "total_trips": 0,
        "classified_trips": 0,
        "unclassified_trips": 0,
        "overall_total_distance": 0.0,
        "overall_assisted_distance": 0.0,
        "overall_assisted_share": None,
        "high_assisted": dict(empty_group),
        "low_assisted": dict(empty_group),
        "consumption_delta": None,
        "top_assisted_trips": [],
        "distance_unit": UNKNOWN_UNIT,
        "speed_unit": UNKNOWN_UNIT,
        "energy_unit": UNKNOWN_UNIT,
        "unit_caveat": UNIT_CAVEAT,
    }


def _compute_assisted_from_rows(
    vin: str, rows: Iterable[Any]
) -> Dict[str, Any]:
    high = _new_assisted_group()
    low = _new_assisted_group()
    total_trips = 0
    classified = 0
    unclassified = 0
    candidates: List[Dict[str, Any]] = []

    for row in rows:
        total_trips += 1
        dist = _positive(row["distance"])
        assisted_raw = _non_negative(row["assisted_distance"])
        if dist is None or assisted_raw is None:
            unclassified += 1
            continue

        assisted = min(assisted_raw, dist)
        share_raw = assisted / dist
        if not math.isfinite(share_raw):
            unclassified += 1
            continue
        share = min(1.0, share_raw)

        classified += 1
        bucket = high if share >= _ASSISTED_HIGH_THRESHOLD else low
        bucket["trip_count"] += 1
        if (
            math.isfinite(bucket["total_distance"] + dist)
            and math.isfinite(bucket["assisted_distance"] + assisted)
        ):
            bucket["total_distance"] += dist
            bucket["assisted_distance"] += assisted

        speed = _non_negative(row["avg_speed"])
        if speed is not None:
            speed_prod = _safe_mul(speed, dist)
            if (
                speed_prod is not None
                and math.isfinite(bucket["speed_num"] + speed_prod)
                and math.isfinite(bucket["speed_den"] + dist)
            ):
                bucket["speed_num"] += speed_prod
                bucket["speed_den"] += dist

        energy = _num(row["energy_per_distance"])
        if energy is not None:
            energy_prod = _safe_mul(energy, dist)
            if (
                energy_prod is not None
                and math.isfinite(bucket["energy_num"] + energy_prod)
                and math.isfinite(bucket["energy_den"] + dist)
            ):
                bucket["energy_num"] += energy_prod
                bucket["energy_den"] += dist
                bucket["energy_values"].append(energy)

        if assisted > 0.0:
            candidates.append(
                {
                    "trip_id": int(row["trip_id"]),
                    "start_ts_ms": row["start_ts_ms"],
                    "distance": round(dist, 2),
                    "assisted_distance": round(assisted, 2),
                    "assisted_share": round(share, 4),
                    "avg_speed": round(speed, 2) if speed is not None else None,
                    "energy_per_distance": (
                        round(energy, 4) if energy is not None else None
                    ),
                }
            )

    high_out = _finalise_assisted_group(high)
    low_out = _finalise_assisted_group(low)

    overall_dist_sum = high["total_distance"] + low["total_distance"]
    overall_assisted_sum = high["assisted_distance"] + low["assisted_distance"]
    overall_dist = overall_dist_sum if math.isfinite(overall_dist_sum) else 0.0
    overall_assisted = (
        overall_assisted_sum if math.isfinite(overall_assisted_sum) else 0.0
    )
    overall_share = _safe_div(overall_assisted, overall_dist, 4)
    if overall_share is not None:
        overall_share = min(1.0, overall_share)

    high_c = high_out["weighted_consumption"]
    low_c = low_out["weighted_consumption"]
    consumption_delta: Optional[float] = None
    if high_c is not None and low_c is not None:
        diff = high_c - low_c
        if math.isfinite(diff):
            consumption_delta = round(diff, 4)

    candidates.sort(
        key=lambda item: (
            -item["assisted_distance"],
            -item["assisted_share"],
            item["trip_id"],
        )
    )

    return {
        "vin": vin,
        "threshold": _ASSISTED_HIGH_THRESHOLD,
        "total_trips": total_trips,
        "classified_trips": classified,
        "unclassified_trips": unclassified,
        "overall_total_distance": round(overall_dist, 2),
        "overall_assisted_distance": round(overall_assisted, 2),
        "overall_assisted_share": overall_share,
        "high_assisted": high_out,
        "low_assisted": low_out,
        "consumption_delta": consumption_delta,
        "top_assisted_trips": candidates[:_TOP_ASSISTED_LIMIT],
        "distance_unit": UNKNOWN_UNIT,
        "speed_unit": UNKNOWN_UNIT,
        "energy_unit": UNKNOWN_UNIT,
        "unit_caveat": UNIT_CAVEAT,
    }


def compute_assisted_driving_breakdown(db: Database, vin: str) -> Dict[str, Any]:
    """Compare high-assisted (``>=50%``) vs low-assisted (``<50%``) trips.

    Trips without a positive ``distance`` or non-negative ``assisted_distance``
    are counted under ``unclassified_trips`` so missing telemetry is never
    mistaken for manual driving.
    """
    cursor = db.aggregate(
        "SELECT trip_id, start_ts_ms, distance, assisted_distance, avg_speed, "
        "energy_per_distance "
        "FROM trips WHERE vin=? "
        "ORDER BY start_ts_ms DESC, trip_id DESC",
        (vin,),
    )
    return _compute_assisted_from_rows(vin, _iter_cursor_rows(cursor))


class _RouteCluster:
    __slots__ = (
        "start_lat_sum",
        "start_lon_sum",
        "end_lat_sum",
        "end_lon_sum",
        "start_lat",
        "start_lon",
        "end_lat",
        "end_lon",
        "count",
        "members",
        "start_cell",
        "end_cell",
    )

    def __init__(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        member: Dict[str, Any],
        start_cell: Optional[Tuple[int, int]] = None,
        end_cell: Optional[Tuple[int, int]] = None,
    ) -> None:
        self.start_lat_sum = start_lat
        self.start_lon_sum = start_lon
        self.end_lat_sum = end_lat
        self.end_lon_sum = end_lon
        self.start_lat = start_lat
        self.start_lon = start_lon
        self.end_lat = end_lat
        self.end_lon = end_lon
        self.count = 1
        self.members: List[Dict[str, Any]] = [member]
        self.start_cell = start_cell
        self.end_cell = end_cell

    def add(
        self,
        start_lat: float,
        start_lon: float,
        end_lat: float,
        end_lon: float,
        member: Dict[str, Any],
    ) -> None:
        self.start_lat_sum += start_lat
        self.start_lon_sum += start_lon
        self.end_lat_sum += end_lat
        self.end_lon_sum += end_lon
        self.count += 1
        inv = 1.0 / self.count
        self.start_lat = self.start_lat_sum * inv
        self.start_lon = self.start_lon_sum * inv
        self.end_lat = self.end_lat_sum * inv
        self.end_lon = self.end_lon_sum * inv
        self.members.append(member)


def _most_common_text(values: Sequence[Optional[str]]) -> Optional[str]:
    cleaned = [v.strip() for v in values if isinstance(v, str) and v.strip()]
    if not cleaned:
        return None
    counts = Counter(cleaned)
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _stream_trip_endpoints(
    db: Database, vin: str
) -> Tuple[Dict[int, Tuple[float, float, float, float]], float]:
    """Extract ``(start_lat, start_lon, end_lat, end_lon)`` per trip with >=2 valid points.

    Aggregates ``MIN(seq)``/``MAX(seq)`` inside SQLite over the primary key
    index and streams only the resulting endpoint rows in bounded batches so
    intermediate GPS points are never materialised in Python.
    """
    endpoints: Dict[int, Tuple[float, float, float, float]] = {}
    cursor = db.aggregate(
        "SELECT vb.trip_id, p1.x, p1.y, p2.x, p2.y "
        "FROM ("
        "  SELECT trip_id, MIN(seq) AS first_seq, MAX(seq) AS last_seq "
        "  FROM trip_track_points "
        "  WHERE vin = ? "
        "    AND typeof(x) IN ('integer', 'real') "
        "    AND typeof(y) IN ('integer', 'real') "
        "    AND x >= -180.0 AND x <= 180.0 "
        "    AND y >= -90.0 AND y <= 90.0 "
        "  GROUP BY trip_id "
        "  HAVING COUNT(*) >= 2"
        ") vb "
        "CROSS JOIN trip_track_points p1 "
        "  ON p1.vin = ? AND p1.trip_id = vb.trip_id AND p1.seq = vb.first_seq "
        "CROSS JOIN trip_track_points p2 "
        "  ON p2.vin = ? AND p2.trip_id = vb.trip_id AND p2.seq = vb.last_seq",
        (vin, vin, vin),
    )

    max_abs_lat = 0.0
    isfinite = math.isfinite
    for row in _iter_cursor_rows(cursor):
        sx = float(row[1])
        sy = float(row[2])
        ex = float(row[3])
        ey = float(row[4])
        if not (
            isfinite(sy)
            and isfinite(sx)
            and isfinite(ey)
            and isfinite(ex)
            and -90.0 <= sy <= 90.0
            and -180.0 <= sx <= 180.0
            and -90.0 <= ey <= 90.0
            and -180.0 <= ex <= 180.0
        ):
            continue
        endpoints[int(row[0])] = (sy, sx, ey, ex)
        a_lat = abs(sy)
        if a_lat > max_abs_lat:
            max_abs_lat = a_lat
        b_lat = abs(ey)
        if b_lat > max_abs_lat:
            max_abs_lat = b_lat

    return endpoints, max_abs_lat


def _cluster_routes_from_rows(
    db: Database,
    vin: str,
    trip_rows: Iterable[Any],
    *,
    radius_m: float = 500.0,
    min_trips: int = 2,
    redact: bool = True,
) -> List[Dict[str, Any]]:
    radius = _positive(radius_m)
    if radius is None:
        raise ValueError(f"radius_m must be finite and > 0, got {radius_m!r}")
    if isinstance(min_trips, bool) or not isinstance(min_trips, int) or min_trips < 1:
        raise ValueError(f"min_trips must be an integer >= 1, got {min_trips!r}")

    endpoints, max_abs_lat = _stream_trip_endpoints(db, vin)
    if not endpoints:
        return []

    # Build dual exact spherical spatial hash grids on both start and end
    # centroids so every cluster within ``radius`` metres is guaranteed to lie
    # in the 3x3 cell neighborhood. Picking the smaller neighborhood keeps both
    # scattered and hub-and-spoke (same start -> many ends) workloads O(1) per trip.
    theta = radius / EARTH_RADIUS_M
    cell_lat = max(math.degrees(theta) * 1.0001, 1e-6)
    use_grid = False
    n_lon_cols = 1
    cell_lon = 360.0
    max_lat_bound = max_abs_lat + cell_lat
    if theta < (math.pi * 0.25) and max_lat_bound < 85.0:
        cos_bound = math.cos(math.radians(max_lat_bound))
        sin_half = math.sin(theta * 0.5)
        if cos_bound > 0.0 and (sin_half / cos_bound) < 0.95:
            min_cell_lon = max(
                math.degrees(2.0 * math.asin(sin_half / cos_bound)) * 1.0001,
                1e-6,
            )
            n_lon_cols = max(1, int(360.0 / min_cell_lon))
            cell_lon = 360.0 / n_lon_cols
            use_grid = n_lon_cols >= 3

    start_grid: Dict[Tuple[int, int], List[_RouteCluster]] = {}
    end_grid: Dict[Tuple[int, int], List[_RouteCluster]] = {}
    clusters: List[_RouteCluster] = []
    floor = math.floor

    def _cell_for(lat: float, lon: float) -> Tuple[int, int]:
        r = floor((lat + 90.0) / cell_lat)
        c = floor((lon + 180.0) / cell_lon) % n_lon_cols
        return (r, c)

    def _collect_3x3(
        grid_map: Dict[Tuple[int, int], List[_RouteCluster]],
        r0: int,
        c0: int,
    ) -> Tuple[int, List[List[_RouteCluster]]]:
        buckets: List[List[_RouteCluster]] = []
        total = 0
        c_prev = (c0 - 1) % n_lon_cols
        c_next = (c0 + 1) % n_lon_cols
        for nr in (r0 - 1, r0, r0 + 1):
            for nc in (c_prev, c0, c_next):
                b = grid_map.get((nr, nc))
                if b:
                    buckets.append(b)
                    total += len(b)
        return total, buckets

    for row in trip_rows:
        tid = int(row["trip_id"])
        ep = endpoints.get(tid)
        if ep is None:
            continue
        start_lat, start_lon, end_lat, end_lon = ep

        best_cluster: Optional[_RouteCluster] = None
        best_cost: Optional[float] = None

        if use_grid:
            sr0, sc0 = _cell_for(start_lat, start_lon)
            er0, ec0 = _cell_for(end_lat, end_lon)
            s_total, s_buckets = _collect_3x3(start_grid, sr0, sc0)
            if s_total > 0:
                e_total, e_buckets = _collect_3x3(end_grid, er0, ec0)
                chosen = s_buckets if s_total <= e_total else e_buckets
                for bucket in chosen:
                    for cluster in bucket:
                        if abs(start_lat - cluster.start_lat) > cell_lat:
                            continue
                        if abs(end_lat - cluster.end_lat) > cell_lat:
                            continue
                        d_start = _haversine_coords_m(
                            start_lat, start_lon, cluster.start_lat, cluster.start_lon
                        )
                        if d_start > radius:
                            continue
                        d_end = _haversine_coords_m(
                            end_lat, end_lon, cluster.end_lat, cluster.end_lon
                        )
                        if d_end > radius:
                            continue
                        cost = d_start + d_end
                        if best_cost is None or cost < best_cost:
                            best_cost = cost
                            best_cluster = cluster
        else:
            for cluster in clusters:
                d_start = _haversine_coords_m(
                    start_lat, start_lon, cluster.start_lat, cluster.start_lon
                )
                if d_start > radius:
                    continue
                d_end = _haversine_coords_m(
                    end_lat, end_lon, cluster.end_lat, cluster.end_lon
                )
                if d_end > radius:
                    continue
                cost = d_start + d_end
                if best_cost is None or cost < best_cost:
                    best_cost = cost
                    best_cluster = cluster

        member = {
            "trip_id": tid,
            "distance": _positive(row["distance"]),
            "assisted_distance": _non_negative(row["assisted_distance"]),
            "duration_ms": _positive(row["duration_ms"]),
            "avg_speed": _non_negative(row["avg_speed"]),
            "energy_per_distance": _num(row["energy_per_distance"]),
            "start_location": row["start_location"],
            "end_location": row["end_location"],
        }

        if best_cluster is None:
            s_ck = _cell_for(start_lat, start_lon) if use_grid else None
            e_ck = _cell_for(end_lat, end_lon) if use_grid else None
            new_cluster = _RouteCluster(
                start_lat,
                start_lon,
                end_lat,
                end_lon,
                member,
                start_cell=s_ck,
                end_cell=e_ck,
            )
            clusters.append(new_cluster)
            if s_ck is not None:
                start_grid.setdefault(s_ck, []).append(new_cluster)
            if e_ck is not None:
                end_grid.setdefault(e_ck, []).append(new_cluster)
        else:
            old_s_ck = best_cluster.start_cell
            old_e_ck = best_cluster.end_cell
            best_cluster.add(start_lat, start_lon, end_lat, end_lon, member)
            if use_grid:
                new_s_ck = _cell_for(best_cluster.start_lat, best_cluster.start_lon)
                if new_s_ck != old_s_ck:
                    if old_s_ck is not None:
                        old_bucket = start_grid.get(old_s_ck)
                        if old_bucket is not None:
                            old_bucket.remove(best_cluster)
                            if not old_bucket:
                                del start_grid[old_s_ck]
                    best_cluster.start_cell = new_s_ck
                    start_grid.setdefault(new_s_ck, []).append(best_cluster)
                new_e_ck = _cell_for(best_cluster.end_lat, best_cluster.end_lon)
                if new_e_ck != old_e_ck:
                    if old_e_ck is not None:
                        old_bucket = end_grid.get(old_e_ck)
                        if old_bucket is not None:
                            old_bucket.remove(best_cluster)
                            if not old_bucket:
                                del end_grid[old_e_ck]
                    best_cluster.end_cell = new_e_ck
                    end_grid.setdefault(new_e_ck, []).append(best_cluster)

    qualifying = [c for c in clusters if c.count >= min_trips]
    if not qualifying:
        return []

    def _sort_key(c: _RouteCluster) -> Tuple[int, float, int]:
        dists = [m["distance"] for m in c.members if m["distance"] is not None]
        avg_d = _safe_mean(dists, 6) or 0.0
        first_tid = min(m["trip_id"] for m in c.members)
        return (-c.count, -avg_d, first_tid)

    qualifying.sort(key=_sort_key)

    routes: List[Dict[str, Any]] = []
    for idx, cluster in enumerate(qualifying, start=1):
        members = cluster.members
        trip_ids = sorted(m["trip_id"] for m in members)
        dists = [m["distance"] for m in members if m["distance"] is not None]
        total_dist_opt = _safe_fsum(dists)
        total_dist = total_dist_opt if total_dist_opt is not None else 0.0
        avg_dist = _safe_mean(dists, 2)

        energies = [
            m["energy_per_distance"]
            for m in members
            if m["energy_per_distance"] is not None
        ]
        weighted_e_num = 0.0
        weighted_e_den = 0.0
        for m in members:
            e_val = m["energy_per_distance"]
            d_val = m["distance"]
            if e_val is not None and d_val is not None:
                prod = _safe_mul(e_val, d_val)
                if (
                    prod is not None
                    and math.isfinite(weighted_e_num + prod)
                    and math.isfinite(weighted_e_den + d_val)
                ):
                    weighted_e_num += prod
                    weighted_e_den += d_val

        best_c = round(min(energies), 4) if energies else None
        worst_c = round(max(energies), 4) if energies else None
        if weighted_e_den > 0.0:
            avg_c: Optional[float] = _safe_div(weighted_e_num, weighted_e_den, 4)
        elif energies:
            avg_c = _safe_mean(energies, 4)
        else:
            avg_c = None

        durations = [
            m["duration_ms"] for m in members if m["duration_ms"] is not None
        ]
        avg_dur_ms = _safe_mean(durations, 1)

        speeds = [m["avg_speed"] for m in members if m["avg_speed"] is not None]
        avg_speed = _safe_mean(speeds, 2)

        assisted_num = 0.0
        assisted_den = 0.0
        for m in members:
            a_val = m["assisted_distance"]
            d_val = m["distance"]
            if a_val is not None and d_val is not None:
                clamped_a = min(a_val, d_val)
                if (
                    math.isfinite(assisted_num + clamped_a)
                    and math.isfinite(assisted_den + d_val)
                ):
                    assisted_num += clamped_a
                    assisted_den += d_val
        avg_assisted_share = _safe_div(assisted_num, assisted_den, 4)
        if avg_assisted_share is not None:
            avg_assisted_share = min(1.0, avg_assisted_share)

        entry: Dict[str, Any] = {
            "route_id": f"route-{idx}",
            "label": f"Route #{idx}",
            "trip_count": cluster.count,
            "trip_ids": trip_ids,
            "total_distance": round(total_dist, 2),
            "avg_distance": avg_dist,
            "best_consumption": best_c,
            "avg_consumption": avg_c,
            "worst_consumption": worst_c,
            "avg_duration_ms": avg_dur_ms,
            "avg_speed": avg_speed,
            "avg_assisted_share": avg_assisted_share,
            "distance_unit": UNKNOWN_UNIT,
            "energy_unit": UNKNOWN_UNIT,
            "duration_unit": UNKNOWN_UNIT,
        }

        if not redact:
            start_loc = _most_common_text([m["start_location"] for m in members])
            end_loc = _most_common_text([m["end_location"] for m in members])
            if start_loc and end_loc:
                entry["label"] = f"{start_loc} -> {end_loc}"
            entry["start_location"] = start_loc
            entry["end_location"] = end_loc
            entry["start_center"] = {
                "lat": round(cluster.start_lat, 5),
                "lon": round(cluster.start_lon, 5),
            }
            entry["end_center"] = {
                "lat": round(cluster.end_lat, 5),
                "lon": round(cluster.end_lon, 5),
            }

        routes.append(entry)

    return routes


def cluster_recurring_routes(
    db: Database,
    vin: str,
    *,
    radius_m: float = 500.0,
    min_trips: int = 2,
    redact: bool = True,
) -> List[Dict[str, Any]]:
    """Cluster trips with matching start and end track endpoints into corridors.

    Endpoint matching is directional (start-to-start and end-to-end within
    ``radius_m`` via great-circle distance) so uphill and downhill legs keep
    distinct energy statistics. When ``redact=True`` (default), corridors are
    named ``Route #1``, ``Route #2``, ... with all coordinates and
    street/location strings stripped from the returned dicts.
    """
    radius = _positive(radius_m)
    if radius is None:
        raise ValueError(f"radius_m must be finite and > 0, got {radius_m!r}")
    if isinstance(min_trips, bool) or not isinstance(min_trips, int) or min_trips < 1:
        raise ValueError(f"min_trips must be an integer >= 1, got {min_trips!r}")

    trip_cursor = db.aggregate(
        "SELECT trip_id, start_ts_ms, duration_ms, distance, assisted_distance, "
        "avg_speed, energy_per_distance, start_location, end_location "
        "FROM trips WHERE vin=? "
        "ORDER BY COALESCE(start_ts_ms, 0) ASC, trip_id ASC",
        (vin,),
    )
    return _cluster_routes_from_rows(
        db,
        vin,
        _iter_cursor_rows(trip_cursor),
        radius_m=radius,
        min_trips=min_trips,
        redact=redact,
    )


def build_trip_analytics_summary(
    db: Database,
    *,
    vin: Optional[str] = None,
    redact: bool = True,
) -> Dict[str, Any]:
    """Assemble speed-efficiency, assisted-driving, and recurring-route analytics."""
    target_vin = _resolve_vin(db, vin)
    if not target_vin:
        return {
            "vin": None,
            "vin_masked": "UNKNOWN",
            "redacted": bool(redact),
            "trip_count": 0,
            "total_distance": 0.0,
            "weighted_consumption": None,
            "overall_assisted_share": None,
            "speed_buckets": _empty_speed_buckets(None),
            "assisted_breakdown": _empty_assisted_breakdown(None),
            "recurring_routes": [],
            "distance_unit": UNKNOWN_UNIT,
            "energy_unit": UNKNOWN_UNIT,
            "unit_caveat": UNIT_CAVEAT,
        }

    # Single streamed scan of ``trips`` shared across all three sub-analyses + totals.
    trip_cursor = db.aggregate(
        "SELECT trip_id, start_ts_ms, duration_ms, distance, assisted_distance, "
        "avg_speed, energy_per_distance, start_location, end_location "
        "FROM trips WHERE vin=? "
        "ORDER BY COALESCE(start_ts_ms, 0) ASC, trip_id ASC",
        (target_vin,),
    )
    rows = list(_iter_cursor_rows(trip_cursor))

    speed_buckets = _compute_speed_efficiency_from_rows(target_vin, rows)
    assisted_breakdown = _compute_assisted_from_rows(target_vin, rows)
    recurring_routes = _cluster_routes_from_rows(
        db, target_vin, rows, redact=redact
    )

    total_distance = 0.0
    weighted_e_num = 0.0
    weighted_e_den = 0.0
    for row in rows:
        dist = _positive(row["distance"])
        if dist is not None:
            if math.isfinite(total_distance + dist):
                total_distance += dist
            energy = _num(row["energy_per_distance"])
            if energy is not None:
                prod = _safe_mul(energy, dist)
                if (
                    prod is not None
                    and math.isfinite(weighted_e_num + prod)
                    and math.isfinite(weighted_e_den + dist)
                ):
                    weighted_e_num += prod
                    weighted_e_den += dist

    weighted_consumption = _safe_div(weighted_e_num, weighted_e_den, 4)

    vin_masked = _mask_vin(target_vin)
    display_vin = vin_masked if redact else target_vin
    if redact:
        speed_buckets["vin"] = display_vin
        assisted_breakdown["vin"] = display_vin

    return {
        "vin": display_vin,
        "vin_masked": vin_masked,
        "redacted": bool(redact),
        "trip_count": len(rows),
        "total_distance": round(total_distance, 2),
        "weighted_consumption": weighted_consumption,
        "overall_assisted_share": assisted_breakdown["overall_assisted_share"],
        "speed_buckets": speed_buckets,
        "assisted_breakdown": assisted_breakdown,
        "recurring_routes": recurring_routes,
        "distance_unit": UNKNOWN_UNIT,
        "energy_unit": UNKNOWN_UNIT,
        "unit_caveat": UNIT_CAVEAT,
    }


def _fmt_num(val: Optional[float], decimals: int = 2, suffix: str = "") -> str:
    if val is None or not math.isfinite(val):
        return "—"
    return f"{val:.{decimals}f}{suffix}"


def _fmt_pct(share: Optional[float]) -> str:
    if share is None or not math.isfinite(share):
        return "—"
    return f"{share * 100.0:.1f}%"


def _fmt_duration(duration_ms: Optional[float]) -> str:
    if duration_ms is None or not math.isfinite(duration_ms) or duration_ms < 0.0:
        return "—"
    minutes = duration_ms / 60_000.0
    total_min = int(round(minutes))
    if total_min >= 60:
        hours, rem = divmod(total_min, 60)
        return f"{hours}h {rem:02d}m*"
    return f"{minutes:.1f} min*"


def _render_speed_bar_svg(buckets: Sequence[Dict[str, Any]]) -> str:
    width, height = 860, 300
    pad_l, pad_r, pad_t, pad_b = 62, 24, 28, 52
    pw = width - pad_l - pad_r
    ph = height - pad_t - pad_b

    valid_vals = [
        float(b["weighted_energy_per_distance"])
        for b in buckets
        if b["weighted_energy_per_distance"] is not None
        and isinstance(b["weighted_energy_per_distance"], (int, float))
        and not isinstance(b["weighted_energy_per_distance"], bool)
        and math.isfinite(float(b["weighted_energy_per_distance"]))
    ]
    if not valid_vals:
        return (
            '<div class="empty">暂无包含平均车速与能耗的行程样本'
            "（可运行 <code>xpengmate demo-db</code> 生成示例行程）。</div>"
        )

    max_val = max(max(valid_vals), 0.05)
    scaled = max_val * 1.2 * 20.0
    if math.isfinite(scaled):
        try:
            y_max = math.ceil(scaled) / 20.0
        except OverflowError:
            y_max = max_val
        if not math.isfinite(y_max) or y_max <= 0.0:
            y_max = max_val
    else:
        y_max = max_val
    if y_max <= 0.0:
        y_max = 0.25

    def map_y(val: float) -> float:
        clamped = max(0.0, min(y_max, val))
        return pad_t + ph - (clamped / y_max) * ph

    elems: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Speed bucket vs weighted energy consumption bar chart">',
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#0b1220"/>',
    ]

    # Horizontal gridlines (divide first to avoid overflow when y_max is huge)
    quarter = y_max / 4.0
    for step in range(5):
        v = quarter * step
        y = map_y(v)
        elems.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + pw}" y2="{y:.1f}" '
            'stroke="#1e293b" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{pad_l - 8}" y="{y + 4:.1f}" fill="#94a3b8" font-size="11" '
            f'text-anchor="end">{v:.3f}</text>'
        )

    bar_colors = ("#38bdf8", "#22c55e", "#a78bfa", "#f59e0b", "#fb7185")
    n = max(1, len(buckets))
    slot_w = pw / n
    bar_w = min(84.0, slot_w * 0.56)

    for idx, b in enumerate(buckets):
        cx = pad_l + slot_w * idx + slot_w / 2.0
        bx = cx - bar_w / 2.0
        val = b["weighted_energy_per_distance"]
        val_finite = (
            val is not None
            and isinstance(val, (int, float))
            and not isinstance(val, bool)
            and math.isfinite(float(val))
        )
        label = html.escape(str(b["bucket"]))
        trips = int(b["trip_count"])
        color = bar_colors[idx % len(bar_colors)]

        if val_finite:
            fval = float(val)
            y_top = map_y(max(0.0, fval))
            bar_h = max(2.0, (pad_t + ph) - y_top)
            elems.append(
                f'<rect x="{bx:.1f}" y="{y_top:.1f}" width="{bar_w:.1f}" '
                f'height="{bar_h:.1f}" rx="6" fill="{color}" fill-opacity="0.88"/>'
            )
            elems.append(
                f'<text x="{cx:.1f}" y="{max(pad_t + 10, y_top - 6):.1f}" '
                f'fill="#e2e8f0" font-size="11" font-weight="600" '
                f'text-anchor="middle">{fval:.3f}</text>'
            )
        else:
            elems.append(
                f'<rect x="{bx:.1f}" y="{pad_t + ph - 16:.1f}" width="{bar_w:.1f}" '
                'height="16" rx="4" fill="none" stroke="#334155" '
                'stroke-dasharray="4 3"/>'
            )
            elems.append(
                f'<text x="{cx:.1f}" y="{pad_t + ph - 4:.1f}" fill="#64748b" '
                'font-size="10" text-anchor="middle">—</text>'
            )

        elems.append(
            f'<text x="{cx:.1f}" y="{pad_t + ph + 18:.1f}" fill="#cbd5e1" '
            f'font-size="12" font-weight="600" text-anchor="middle">{label}</text>'
        )
        elems.append(
            f'<text x="{cx:.1f}" y="{pad_t + ph + 34:.1f}" fill="#94a3b8" '
            f'font-size="10" text-anchor="middle">n={trips}</text>'
        )

    elems.append(
        '<text x="14" y="16" fill="#64748b" font-size="10">'
        '能耗/距离 (加权, unit unconfirmed)</text>'
    )
    elems.append(
        f'<text x="{pad_l + pw / 2:.1f}" y="{height - 4}" fill="#64748b" '
        'font-size="10" text-anchor="middle">平均车速区间 (unit unconfirmed)</text>'
    )
    elems.append("</svg>")
    return "\n".join(elems)


def render_trip_analytics_html(
    db: Database,
    *,
    vin: Optional[str] = None,
) -> str:
    """Render a zero-CDN dark-mode HTML trip analytics report (always redacted)."""
    summary = build_trip_analytics_summary(db, vin=vin, redact=True)
    speed_data = summary["speed_buckets"]
    assisted = summary["assisted_breakdown"]
    routes = summary["recurring_routes"]

    svg_chart = _render_speed_bar_svg(speed_data["buckets"])

    bucket_rows = ""
    for b in speed_data["buckets"]:
        bucket_rows += (
            "<tr>"
            f"<td><strong>{html.escape(b['bucket'])}</strong></td>"
            f"<td>{b['trip_count']}</td>"
            f"<td>{_fmt_num(b['total_distance'], 1)}</td>"
            f"<td>{_fmt_num(b['weighted_energy_per_distance'], 4)}</td>"
            f"<td>{_fmt_num(b['unweighted_energy_per_distance'], 4)}</td>"
            f"<td>{_fmt_pct(b['avg_assisted_share'])}</td>"
            "</tr>"
        )

    high = assisted["high_assisted"]
    low = assisted["low_assisted"]
    high_pct_w = min(100.0, max(0.0, (high["assisted_share"] or 0.0) * 100.0))
    low_pct_w = min(100.0, max(0.0, (low["assisted_share"] or 0.0) * 100.0))

    delta_val = assisted["consumption_delta"]
    if delta_val is None:
        delta_badge = '<span class="badge muted">样本不足，暂无差值</span>'
    elif delta_val <= 0:
        delta_badge = (
            f'<span class="badge good">高智驾较省 {abs(delta_val):.4f}</span>'
        )
    else:
        delta_badge = (
            f'<span class="badge warn">高智驾多耗 +{delta_val:.4f}</span>'
        )

    top_rows = ""
    for tr in assisted["top_assisted_trips"]:
        top_rows += (
            "<tr>"
            f"<td>#{tr['trip_id']}</td>"
            f"<td>{_fmt_num(tr['distance'], 1)}</td>"
            f"<td>{_fmt_num(tr['assisted_distance'], 1)}</td>"
            f"<td>{_fmt_pct(tr['assisted_share'])}</td>"
            f"<td>{_fmt_num(tr['avg_speed'], 1)}</td>"
            f"<td>{_fmt_num(tr['energy_per_distance'], 4)}</td>"
            "</tr>"
        )
    if not top_rows:
        top_rows = '<tr><td colspan="6" class="muted">暂无辅助驾驶行程记录</td></tr>'

    route_rows = ""
    for r in routes:
        route_rows += (
            "<tr>"
            f"<td><strong>{html.escape(r['label'])}</strong></td>"
            f"<td>{r['trip_count']}</td>"
            f"<td>{_fmt_num(r['avg_distance'], 1)}</td>"
            f"<td>{_fmt_num(r['best_consumption'], 4)}</td>"
            f"<td>{_fmt_num(r['avg_consumption'], 4)}</td>"
            f"<td>{_fmt_num(r['worst_consumption'], 4)}</td>"
            f"<td>{html.escape(_fmt_duration(r['avg_duration_ms']))}</td>"
            f"<td>{_fmt_pct(r['avg_assisted_share'])}</td>"
            "</tr>"
        )
    if not route_rows:
        route_rows = (
            '<tr><td colspan="8" class="muted">'
            "暂无高频重复通勤走廊（需至少 2 次同起终点轨迹）</td></tr>"
        )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>XPengMate · 行程能效与智驾分析</title>
<style>
  :root {{
    --bg:#090e1a; --panel:#111827; --panel2:#182234; --line:#243044;
    --fg:#e5edf7; --muted:#94a3b8; --accent:#38bdf8; --good:#22c55e; --warn:#f59e0b;
    --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--fg); font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
  a {{ color:var(--accent); text-decoration:none; }}
  .wrap {{ max-width:1100px; margin:0 auto; padding:22px 18px 48px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:18px; }}
  h1 {{ font-size:20px; margin:0; }}
  .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .nav {{ display:flex; gap:8px; flex-wrap:wrap; }}
  .pill {{ background:var(--panel2); border:1px solid var(--line); border-radius:999px; padding:5px 12px; font-size:12px; color:var(--fg); }}
  .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:16px; }}
  .kpi {{ background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:14px; }}
  .kpi .lbl {{ color:var(--muted); font-size:12px; }}
  .kpi .val {{ font-size:22px; font-weight:700; margin-top:4px; font-family:var(--mono); }}
  .card {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:16px; }}
  .card h2 {{ font-size:15px; margin:0 0 10px; color:#cbd5e1; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; }}
  .split {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px; margin-bottom:14px; }}
  .box {{ background:var(--panel2); border:1px solid var(--line); border-radius:12px; padding:14px; }}
  .box h3 {{ margin:0 0 8px; font-size:14px; color:#e2e8f0; }}
  .stat-row {{ display:flex; justify-content:space-between; padding:3px 0; font-size:13px; }}
  .bar-track {{ height:8px; background:#0b1220; border-radius:999px; overflow:hidden; margin:8px 0 10px; }}
  .bar-fill {{ height:100%; border-radius:999px; background:var(--accent); }}
  .bar-fill.good {{ background:var(--good); }}
  .badge {{ font-size:12px; padding:3px 10px; border-radius:999px; border:1px solid var(--line); font-weight:500; }}
  .badge.good {{ color:#86efac; border-color:#166534; background:#052e16; }}
  .badge.warn {{ color:#fcd34d; border-color:#854d0e; background:#422006; }}
  svg {{ width:100%; height:auto; display:block; }}
  .empty {{ padding:28px 16px; text-align:center; color:var(--muted); background:#0b1220; border-radius:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }}
  th {{ color:var(--muted); font-weight:600; }}
  .muted {{ color:var(--muted); }}
  .table-wrap {{ overflow-x:auto; }}
  footer {{ color:var(--muted); font-size:12px; margin-top:18px; line-height:1.6; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>XPengMate · 行程能效与智驾分析</h1>
      <div class="sub">VIN: {html.escape(summary['vin_masked'])} · 路线坐标与地址已脱敏 · 零 CDN 离线 SVG</div>
    </div>
    <nav class="nav">
      <a class="pill" href="/">← 静态总览</a>
      <a class="pill" href="/live">实时驾驶舱</a>
      <a class="pill" href="/bms">150 电芯体检</a>
      <a class="pill" href="/charges/compare">快充对比</a>
    </nav>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="lbl">分析行程数</div><div class="val">{summary['trip_count']}</div></div>
    <div class="kpi"><div class="lbl">累计里程 (unit unconfirmed)</div><div class="val">{_fmt_num(summary['total_distance'], 1)}</div></div>
    <div class="kpi"><div class="lbl">加权平均能耗/距离</div><div class="val">{_fmt_num(summary['weighted_consumption'], 4)}</div></div>
    <div class="kpi"><div class="lbl">整体智驾占比</div><div class="val">{_fmt_pct(summary['overall_assisted_share'])}</div></div>
    <div class="kpi"><div class="lbl">高频重复走廊</div><div class="val">{len(routes)}</div></div>
  </section>

  <section class="card">
    <h2>速度区间 vs 加权能耗分布</h2>
    {svg_chart}
    <div class="table-wrap" style="margin-top:12px;">
      <table>
        <thead>
          <tr>
            <th>速度区间</th><th>行程数</th><th>累计距离</th>
            <th>加权能耗/距离</th><th>非加权均值</th><th>平均智驾占比</th>
          </tr>
        </thead>
        <tbody>{bucket_rows}</tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>辅助驾驶占比对比（阈值 50%）{delta_badge}</h2>
    <div class="split">
      <div class="box">
        <h3>高智驾行程（&ge; 50%）</h3>
        <div class="bar-track"><div class="bar-fill good" style="width:{high_pct_w:.1f}%"></div></div>
        <div class="stat-row"><span class="muted">行程数</span><span>{high['trip_count']}</span></div>
        <div class="stat-row"><span class="muted">累计距离</span><span>{_fmt_num(high['total_distance'], 1)}</span></div>
        <div class="stat-row"><span class="muted">智驾里程</span><span>{_fmt_num(high['assisted_distance'], 1)} ({_fmt_pct(high['assisted_share'])})</span></div>
        <div class="stat-row"><span class="muted">加权均速</span><span>{_fmt_num(high['avg_speed'], 1)}</span></div>
        <div class="stat-row"><span class="muted">加权能耗/距离</span><span>{_fmt_num(high['weighted_consumption'], 4)}</span></div>
      </div>
      <div class="box">
        <h3>低智驾行程（&lt; 50%）</h3>
        <div class="bar-track"><div class="bar-fill" style="width:{low_pct_w:.1f}%"></div></div>
        <div class="stat-row"><span class="muted">行程数</span><span>{low['trip_count']}</span></div>
        <div class="stat-row"><span class="muted">累计距离</span><span>{_fmt_num(low['total_distance'], 1)}</span></div>
        <div class="stat-row"><span class="muted">智驾里程</span><span>{_fmt_num(low['assisted_distance'], 1)} ({_fmt_pct(low['assisted_share'])})</span></div>
        <div class="stat-row"><span class="muted">加权均速</span><span>{_fmt_num(low['avg_speed'], 1)}</span></div>
        <div class="stat-row"><span class="muted">加权能耗/距离</span><span>{_fmt_num(low['weighted_consumption'], 4)}</span></div>
      </div>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Top 智驾行程</th><th>总距离</th><th>智驾里程</th>
            <th>智驾占比</th><th>均速</th><th>能耗/距离</th>
          </tr>
        </thead>
        <tbody>{top_rows}</tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>高频通勤走廊（已匿名脱敏）</h2>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>走廊编号</th><th>次数</th><th>平均距离</th>
            <th>最佳能耗</th><th>平均能耗</th><th>最差能耗</th>
            <th>平均时长</th><th>平均智驾占比</th>
          </tr>
        </thead>
        <tbody>{route_rows}</tbody>
      </table>
    </div>
  </section>

  <footer>
    注：{html.escape(summary['unit_caveat'])}。带 * 的时长按毫秒字段换算（原始单位待实车抓包确认）。所有起终点经纬度与地址文本已按 R12 隐私规范剥离。
  </footer>
</div>
</body>
</html>
"""

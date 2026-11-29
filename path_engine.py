"""
Canonical Path Geometry & Provenance Engine for MyLifeBits.

Single source of truth for decoding GMS timelinePath protobufs, cleaning GPS
trajectories (spike rejection, rectangle artifact removal, deduplication),
multi-waypoint OSRM street snapping with SQLite caching, and idempotent
backfill of unsnapped movement segments.

Provenance hierarchy (`path_source`):
  1. TAKEOUT_SNAPPED    - Authentic Google Takeout / Pixel Export snapped polyline
  2. OSRM_SNAPPED       - Street-following OSRM route (guided by GMS waypoints when available)
  3. GMS_TIMELINE_PATH  - Device-recorded waypoints decoded from `raw_path_segments`
  4. GREAT_CIRCLE       - Geodesic arc endpoints for FLYING / long-haul air legs
  5. CHORD_FALLBACK     - Explicit 2-point straight chord when no route is available
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import ssl
import struct
import time
import urllib.request
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from breadcrumbs import haversine_distance

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "timeline_viewer.db")
DEFAULT_CACHE_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snapped_routes_cache.db")
_SSL_CTX = ssl.create_default_context()
_MAX_OSRM_BYTES = 2 * 1024 * 1024
_MAX_OSRM_WAYPOINTS = 15


@dataclass(frozen=True)
class PathResult:
    points: List[List[float]]
    has_snapped_path: int
    path_source: str
    distance_meters: Optional[float] = None


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("Malformed varint")
    raise ValueError("Truncated varint")


def _decode_proto_fields(buf: bytes) -> Dict[int, List[Tuple[str, object]]]:
    fields: Dict[int, List[Tuple[str, object]]] = {}
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            fields.setdefault(field_num, []).append(("varint", val))
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("Truncated fixed64")
            fields.setdefault(field_num, []).append(("fixed64", buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > n:
                raise ValueError("Truncated length-delimited field")
            fields.setdefault(field_num, []).append(("bytes", buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("Truncated fixed32")
            fields.setdefault(field_num, []).append(("fixed32", buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"Unsupported wire_type {wire_type}")
    return fields


def _read_packed_varints(buf: bytes) -> List[int]:
    out: List[int] = []
    pos = 0
    n = len(buf)
    while pos < n:
        val, pos = _read_varint(buf, pos)
        out.append(val)
    return out


def _is_valid_latlng(lat: object, lng: object) -> bool:
    if lat is None or lng is None:
        return False
    try:
        la = float(lat)  # type: ignore[arg-type]
        lo = float(lng)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(la) and math.isfinite(lo)):
        return False
    if abs(la) > 90.0 or abs(lo) > 180.0:
        return False
    if abs(la) < 1e-6 and abs(lo) < 1e-6:
        return False
    return True


def decode_gms_timeline_path(
    semantic_segment_blob: bytes,
    start_timestamp_seconds: int,
) -> List[Tuple[float, float, int]]:
    """
    Decodes a GMS `raw_path_segments.semantic_segment` protobuf BLOB into
    `[(lat, lng, epoch_seconds), ...]`.

    Wire layout (verified against GMSCore ODLH):
      field 3 -> field 3 ->
        field 4: packed sfixed32 lat_e7
        field 5: packed sfixed32 lng_e7
        field 6: packed varint offset_minutes from start_timestamp_seconds
    """
    if not semantic_segment_blob:
        return []
    try:
        top = _decode_proto_fields(semantic_segment_blob)
        if 3 not in top or top[3][0][0] != "bytes":
            return []
        f3 = _decode_proto_fields(top[3][0][1])  # type: ignore[arg-type]
        if 3 not in f3 or f3[3][0][0] != "bytes":
            return []
        f3_3 = _decode_proto_fields(f3[3][0][1])  # type: ignore[arg-type]
        if 4 not in f3_3 or 5 not in f3_3:
            return []
        b_lats = f3_3[4][0][1]
        b_lngs = f3_3[5][0][1]
        if not isinstance(b_lats, bytes) or not isinstance(b_lngs, bytes):
            return []
        if len(b_lats) == 0 or len(b_lats) % 4 != 0 or len(b_lngs) != len(b_lats):
            return []

        count = len(b_lats) // 4
        lats = [v / 1e7 for v in struct.unpack(f"<{count}i", b_lats)]
        lngs = [v / 1e7 for v in struct.unpack(f"<{count}i", b_lngs)]

        offsets: List[int] = []
        if 6 in f3_3 and isinstance(f3_3[6][0][1], bytes):
            offsets = _read_packed_varints(f3_3[6][0][1])  # type: ignore[arg-type]

        pts: List[Tuple[float, float, int]] = []
        for idx in range(count):
            lat, lng = lats[idx], lngs[idx]
            if not _is_valid_latlng(lat, lng):
                continue
            off_min = offsets[idx] if idx < len(offsets) else idx
            ts = int(start_timestamp_seconds) + int(off_min) * 60
            pts.append((round(lat, 6), round(lng, 6), ts))
        return pts
    except Exception:
        return []


def is_synthetic_rectangle_path(pts: Sequence[Sequence[float]]) -> bool:
    """Detects artificial axis-aligned L-step corners or closed bounding boxes."""
    if not pts:
        return False
    if len(pts) == 3:
        p1, p2, p3 = pts[0], pts[1], pts[2]
        return (abs(p2[0] - p1[0]) < 1e-5 and abs(p2[1] - p3[1]) < 1e-5) or (
            abs(p2[0] - p3[0]) < 1e-5 and abs(p2[1] - p1[1]) < 1e-5
        )
    if len(pts) in (4, 5) and abs(pts[0][0] - pts[-1][0]) < 1e-6 and abs(pts[0][1] - pts[-1][1]) < 1e-6:
        return True
    return False


def is_non_collinear_path(pts: Sequence[Sequence[float]], min_dev_deg: float = 0.00005) -> bool:
    """
    Returns True iff path has >= 3 points and at least one interior point deviates
    from the start->end chord by more than `min_dev_deg` (~5.5m).
    """
    if len(pts) < 3:
        return False
    p1, p2 = pts[0], pts[-1]
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    denom = math.hypot(dx, dy)
    if denom <= 1e-7:
        # Loop route (start ≈ end): check max excursion from start
        max_excursion = max(math.hypot(p[0] - p1[0], p[1] - p1[1]) for p in pts[1:-1])
        return max_excursion > min_dev_deg
    max_dev = max(
        abs(dy * p[0] - dx * p[1] + p2[0] * p1[1] - p2[1] * p1[0]) / denom
        for p in pts[1:-1]
    )
    return max_dev > min_dev_deg


def clean_path_geometry(pts: Sequence[Sequence[float]]) -> List[List[float]]:
    """
    Deduplicates consecutive identical coordinates and strips single-point GPS
    teleportation spikes (triangle-inequality outlier > 500m and > 4x bypass span).
    """
    valid: List[List[float]] = []
    for p in pts:
        if len(p) < 2 or not _is_valid_latlng(p[0], p[1]):
            continue
        lat, lng = round(float(p[0]), 6), round(float(p[1]), 6)
        if not valid or abs(lat - valid[-1][0]) > 1e-5 or abs(lng - valid[-1][1]) > 1e-5:
            valid.append([lat, lng])

    if len(valid) < 3:
        return valid

    # Strip interior GPS spikes
    cleaned: List[List[float]] = [valid[0]]
    for i in range(1, len(valid) - 1):
        prev_pt = cleaned[-1]
        cur_pt = valid[i]
        next_pt = valid[i + 1]
        d_prev = haversine_distance(prev_pt[0], prev_pt[1], cur_pt[0], cur_pt[1])
        d_next = haversine_distance(cur_pt[0], cur_pt[1], next_pt[0], next_pt[1])
        d_bypass = haversine_distance(prev_pt[0], prev_pt[1], next_pt[0], next_pt[1])
        if d_prev > 500.0 and d_next > 500.0 and (d_prev + d_next) > max(1200.0, 4.0 * d_bypass):
            continue
        cleaned.append(cur_pt)
    cleaned.append(valid[-1])
    return cleaned


def _downsample_waypoints(pts: List[List[float]], max_pts: int = _MAX_OSRM_WAYPOINTS) -> List[List[float]]:
    if len(pts) <= max_pts:
        return pts
    step = (len(pts) - 1) / float(max_pts - 1)
    indices = sorted({0, len(pts) - 1, *(int(round(i * step)) for i in range(max_pts))})
    return [pts[i] for i in indices]


def _activity_to_osrm_profile(activity_type: str) -> str:
    m = (activity_type or "").upper()
    if any(k in m for k in ("WALK", "FOOT", "RUN", "HIK")):
        return "foot"
    if any(k in m for k in ("CYCL", "BIKE", "BICYCLE", "SCOOTER")):
        return "bike"
    return "driving"


def _init_route_cache(cache_db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(cache_db_path, timeout=30.0)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS route_cache (
            route_key TEXT PRIMARY KEY,
            mode TEXT,
            geometry_json TEXT,
            distance_m REAL,
            duration_s REAL
        );
        """
    )
    return conn


def _decode_polyline6(encoded: str) -> List[List[float]]:
    """Decodes Valhalla's precision-6 encoded polyline into [[lat, lng], ...]."""
    pts: List[List[float]] = []
    idx = 0
    lat = 0
    lng = 0
    length = len(encoded)
    while idx < length:
        shift = 0
        result = 0
        while True:
            b = ord(encoded[idx]) - 63
            idx += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        lat += ~(result >> 1) if (result & 1) else (result >> 1)

        shift = 0
        result = 0
        while True:
            b = ord(encoded[idx]) - 63
            idx += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        lng += ~(result >> 1) if (result & 1) else (result >> 1)

        pts.append([round(lat / 1e6, 6), round(lng / 1e6, 6)])
    return pts


def _valhalla_costing(osrm_mode: str) -> Tuple[str, Dict[str, object]]:
    if osrm_mode in ("bike", "cycling"):
        return "bicycle", {"bicycle": {"bicycle_type": "Road", "use_roads": 0.45, "use_hills": 0.4}}
    if osrm_mode in ("foot", "walking"):
        return "pedestrian", {"pedestrian": {"walkway_factor": 0.9}}
    return "auto", {}


def query_osrm_waypoints(
    waypoints: Sequence[Sequence[float]],
    osrm_mode: str = "driving",
    timeout_s: float = 8.0,
    expected_distance_m: Optional[float] = None,
) -> Tuple[Optional[List[List[float]]], Optional[float]]:
    """
    Queries Valhalla (`valhalla1.openstreetmap.de`) with true mode-specific costing
    (`bicycle`, `pedestrian`, `auto`).

    Uses Meili `/trace_route` for multi-waypoint GPS traces (>= 3 points) and
    automatically falls back to clean endpoint `/route` if map-matching fails or
    if noisy GPS pings induce a >1.35x detour over the device-reported distance.
    """
    if len(waypoints) < 2:
        return None, None
    base = os.environ.get("VALHALLA_BASE_URL", "https://valhalla1.openstreetmap.de").rstrip("/")
    costing, costing_options = _valhalla_costing(osrm_mode)
    ua = os.environ.get("HTTP_USER_AGENT", "MyLifeBits/2.0")

    def _call_valhalla(endpoint: str, payload: Dict[str, object]) -> Tuple[Optional[List[List[float]]], Optional[float]]:
        req = urllib.request.Request(
            f"{base}/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": ua},
        )
        with urllib.request.urlopen(req, timeout=timeout_s, context=_SSL_CTX) as resp:
            raw = resp.read(_MAX_OSRM_BYTES + 1)
            if len(raw) > _MAX_OSRM_BYTES:
                return None, None
            data = json.loads(raw.decode("utf-8"))
            trip = data.get("trip")
            if not trip or not trip.get("legs"):
                return None, None
            pts: List[List[float]] = []
            for leg in trip["legs"]:
                shape = leg.get("shape")
                if shape:
                    pts.extend(_decode_polyline6(shape))
            dist_m = float(trip.get("summary", {}).get("length", 0.0)) * 1000.0
            if len(pts) >= 2:
                return pts, dist_m
        return None, None

    if len(waypoints) >= 3:
        try:
            trace_payload: Dict[str, object] = {
                "shape": [{"lat": float(p[0]), "lon": float(p[1])} for p in waypoints],
                "costing": costing,
                "costing_options": costing_options,
                "shape_match": "map_snap",
                "directions_type": "none",
            }
            pts, dist_m = _call_valhalla("trace_route", trace_payload)
            if pts and dist_m is not None:
                # Distance sanity gate: reject trace_route if noisy pings forced a >1.35x detour
                if not expected_distance_m or expected_distance_m < 400.0 or dist_m <= expected_distance_m * 1.35:
                    return pts, dist_m
        except Exception:
            pass

    # Clean endpoint-to-endpoint mode-accurate route
    try:
        route_payload: Dict[str, object] = {
            "locations": [
                {"lat": float(waypoints[0][0]), "lon": float(waypoints[0][1])},
                {"lat": float(waypoints[-1][0]), "lon": float(waypoints[-1][1])},
            ],
            "costing": costing,
            "costing_options": costing_options,
            "directions_type": "none",
        }
        return _call_valhalla("route", route_payload)
    except Exception:
        return None, None


def _route_cache_key(osrm_mode: str, waypoints: Sequence[Sequence[float]]) -> str:
    if len(waypoints) == 2:
        s_lat, s_lng = waypoints[0][0], waypoints[0][1]
        e_lat, e_lng = waypoints[1][0], waypoints[1][1]
        return f"valhalla:{osrm_mode}:{s_lat:.5f},{s_lng:.5f};{e_lat:.5f},{e_lng:.5f}"
    sig = ";".join(f"{p[0]:.5f},{p[1]:.5f}" for p in waypoints)
    digest = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]
    return f"valhalla:{osrm_mode}:trace:{digest}"


def resolve_activity_path(
    *,
    start_lat: Optional[float],
    start_lng: Optional[float],
    end_lat: Optional[float],
    end_lng: Optional[float],
    activity_type: str = "",
    gms_waypoints: Optional[Sequence[Sequence[float]]] = None,
    expected_distance_m: Optional[float] = None,
    allow_osrm: bool = True,
    cache_db_path: str = DEFAULT_CACHE_DB,
    cache_conn: Optional[sqlite3.Connection] = None,
) -> PathResult:
    """
    Resolves the highest-fidelity valid path geometry and explicit `path_source`
    for a single movement segment.
    """
    m_upper = (activity_type or "").upper()
    has_start = _is_valid_latlng(start_lat, start_lng)
    has_end = _is_valid_latlng(end_lat, end_lng)

    clean_gms = clean_path_geometry(gms_waypoints or [])
    if is_synthetic_rectangle_path(clean_gms):
        clean_gms = [clean_gms[0], clean_gms[-1]] if len(clean_gms) >= 2 else []

    if not has_start and clean_gms:
        start_lat, start_lng = clean_gms[0][0], clean_gms[0][1]
        has_start = True
    if not has_end and clean_gms:
        end_lat, end_lng = clean_gms[-1][0], clean_gms[-1][1]
        has_end = True

    if not (has_start and has_end):
        return PathResult(points=[], has_snapped_path=0, path_source="CHORD_FALLBACK")

    s_pt = [round(float(start_lat), 6), round(float(start_lng), 6)]  # type: ignore[arg-type]
    e_pt = [round(float(end_lat), 6), round(float(end_lng), 6)]  # type: ignore[arg-type]
    chord_dist = haversine_distance(s_pt[0], s_pt[1], e_pt[0], e_pt[1])

    # Flights or long-haul air legs never hit OSRM
    if "FLY" in m_upper or chord_dist > 300_000.0:
        return PathResult(points=[s_pt, e_pt], has_snapped_path=0, path_source="GREAT_CIRCLE", distance_meters=chord_dist)

    # Zero-span or trivial micro-hop (< 15m)
    if chord_dist < 15.0 and len(clean_gms) < 3:
        return PathResult(points=[s_pt, e_pt], has_snapped_path=0, path_source="CHORD_FALLBACK", distance_meters=chord_dist)

    # Build guided waypoint list anchored to start/end
    guided: List[List[float]] = [s_pt]
    for pt in clean_gms:
        if haversine_distance(guided[-1][0], guided[-1][1], pt[0], pt[1]) >= 25.0:
            if haversine_distance(pt[0], pt[1], e_pt[0], e_pt[1]) >= 25.0:
                guided.append(pt)
    if haversine_distance(guided[-1][0], guided[-1][1], e_pt[0], e_pt[1]) >= 5.0:
        guided.append(e_pt)
    guided = clean_path_geometry(guided)

    # Attempt OSRM street snapping (cache-first) for ground modes (skip subways/trains/ferries where road snapping misleads)
    is_rail_or_water = any(k in m_upper for k in ("SUBWAY", "TRAIN", "TRAM", "FERRY", "BOAT", "SAIL", "KAYAK"))
    if allow_osrm and not is_rail_or_water and len(guided) >= 2:
        osrm_mode = _activity_to_osrm_profile(m_upper)
        routing_wps = _downsample_waypoints(guided, _MAX_OSRM_WAYPOINTS)
        rkey = _route_cache_key(osrm_mode, routing_wps)

        own_conn = cache_conn is None
        conn = cache_conn or _init_route_cache(cache_db_path)
        try:
            row = conn.execute(
                "SELECT geometry_json, distance_m FROM route_cache WHERE route_key = ?;",
                (rkey,),
            ).fetchone()
            snapped_pts: Optional[List[List[float]]] = None
            snapped_dist: Optional[float] = None
            if row:
                cand = json.loads(row[0])
                if len(cand) >= 2 and not is_synthetic_rectangle_path(cand):
                    snapped_pts = cand
                    snapped_dist = float(row[1]) if row[1] is not None else None
            else:
                snapped_pts, snapped_dist = query_osrm_waypoints(
                    routing_wps, osrm_mode, expected_distance_m=expected_distance_m
                )
                # Detour sanity check: reject wild > 5x detours on > 500m trips
                if snapped_pts and snapped_dist is not None and chord_dist > 500.0 and snapped_dist > chord_dist * 5.0:
                    snapped_pts = None
                if snapped_pts and len(snapped_pts) >= 2 and not is_synthetic_rectangle_path(snapped_pts):
                    conn.execute(
                        "INSERT OR REPLACE INTO route_cache (route_key, mode, geometry_json, distance_m, duration_s) VALUES (?, ?, ?, ?, ?);",
                        (rkey, osrm_mode, json.dumps(snapped_pts), snapped_dist or 0.0, 0.0),
                    )
                    conn.commit()

            if snapped_pts:
                cleaned_snap = clean_path_geometry(snapped_pts)
                if len(cleaned_snap) >= 3 and is_non_collinear_path(cleaned_snap):
                    return PathResult(
                        points=cleaned_snap,
                        has_snapped_path=1,
                        path_source="VALHALLA_SNAPPED",
                        distance_meters=snapped_dist,
                    )
        finally:
            if own_conn:
                conn.close()

    # Fallback 1: authentic GMS timelinePath waypoints if non-collinear
    if len(guided) >= 3 and is_non_collinear_path(guided):
        return PathResult(points=guided, has_snapped_path=1, path_source="GMS_TIMELINE_PATH")

    # Fallback 2: explicit 2-point chord
    return PathResult(points=[s_pt, e_pt], has_snapped_path=0, path_source="CHORD_FALLBACK", distance_meters=chord_dist)


def extract_gms_waypoints_for_window(
    conn: sqlite3.Connection,
    start_ts: float,
    end_ts: float,
    pad_seconds: int = 0,
) -> List[List[float]]:
    """
    Decodes all `raw_path_segments` overlapping `[start_ts, end_ts]` and returns
    chronologically ordered `[lat, lng]` points falling inside the segment window.
    Defaults to strict `pad_seconds=0` to avoid pulling adjacent segments' waypoints.
    """
    rows = conn.execute(
        """
        SELECT start_timestamp_seconds, semantic_segment
        FROM raw_path_segments
        WHERE end_timestamp_seconds >= ? AND start_timestamp_seconds <= ?
        ORDER BY start_timestamp_seconds ASC;
        """,
        (int(start_ts) - pad_seconds, int(end_ts) + pad_seconds),
    ).fetchall()

    timed_pts: List[Tuple[int, float, float]] = []
    lo = int(start_ts) - pad_seconds
    hi = int(end_ts) + pad_seconds
    for s_sec, blob in rows:
        for lat, lng, ts in decode_gms_timeline_path(blob, int(s_sec)):
            if lo <= ts <= hi:
                timed_pts.append((ts, lat, lng))

    timed_pts.sort(key=lambda x: x[0])
    return [[lat, lng] for _, lat, lng in timed_pts]


def backfill_unsnapped_paths(
    db_path: str = DEFAULT_DB_PATH,
    *,
    min_date: Optional[str] = None,
    limit: Optional[int] = None,
    allow_osrm: bool = True,
    force_resnap_osrm: bool = False,
    cache_db_path: str = DEFAULT_CACHE_DB,
    throttle_s: float = 0.0,
) -> Dict[str, int]:
    """
    Idempotently hydrates unsnapped activity segments (`has_snapped_path = 0` or
    missing/2-point `path_points_json`) using `raw_path_segments` + mode-accurate OSRM.

    When `force_resnap_osrm=True`, also re-snaps segments whose `path_source` is
    `'OSRM_SNAPPED'` (preserving authentic `'TAKEOUT_SNAPPED'` / device paths untouched).
    """
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    cache_conn = _init_route_cache(cache_db_path)

    # Ensure path_source column exists idempotently
    cols = {r[1] for r in conn.execute("PRAGMA table_info(segments);").fetchall()}
    if "path_source" not in cols:
        conn.execute("ALTER TABLE segments ADD COLUMN path_source TEXT;")
        conn.commit()

    if force_resnap_osrm:
        target_clause = (
            "(has_snapped_path = 0 OR has_snapped_path IS NULL "
            "OR path_points_json IS NULL OR json_array_length(path_points_json) <= 2 "
            "OR path_source = 'OSRM_SNAPPED')"
        )
    else:
        target_clause = (
            "(has_snapped_path = 0 OR has_snapped_path IS NULL "
            "OR path_points_json IS NULL OR json_array_length(path_points_json) <= 2)"
        )

    where = [
        "segment_type = 'activity'",
        target_clause,
    ]
    params: List[object] = []
    if min_date:
        where.append("date >= ?")
        params.append(min_date)

    sql = f"""
        SELECT id, date, activity_type, start_ts, end_ts, latitude, longitude, end_lat, end_lng,
               distance_meters, path_points_json, has_snapped_path, path_source, source
        FROM segments
        WHERE {" AND ".join(where)}
        ORDER BY date DESC, start_ts ASC
    """
    if limit is not None:
        sql += f" LIMIT {int(limit)}"

    rows = conn.execute(sql, params).fetchall()
    stats = {
        "scanned": len(rows),
        "updated": 0,
        "valhalla_snapped": 0,
        "osrm_snapped": 0,
        "gms_timeline_path": 0,
        "great_circle": 0,
        "chord_fallback": 0,
        "skipped": 0,
    }

    try:
        for row in rows:
            # Never overwrite an already-valid authentic Takeout/device snapped path
            is_prior_osrm = row["path_source"] == "OSRM_SNAPPED"
            if row["has_snapped_path"] == 1 and row["path_points_json"] and not (force_resnap_osrm and is_prior_osrm):
                try:
                    existing = json.loads(row["path_points_json"])
                    if len(existing) >= 3 and is_non_collinear_path(existing):
                        stats["skipped"] += 1
                        continue
                except Exception:
                    pass

            # Guard against stationary zero-distance phantom loops
            if (
                row["latitude"] is not None
                and row["end_lat"] is not None
                and haversine_distance(row["latitude"], row["longitude"], row["end_lat"], row["end_lng"]) < 15.0
                and (row["distance_meters"] or 0.0) < 30.0
            ):
                pts = [[round(float(row["latitude"]), 6), round(float(row["longitude"]), 6)],
                       [round(float(row["end_lat"]), 6), round(float(row["end_lng"]), 6)]]
                conn.execute(
                    "UPDATE segments SET path_points_json = ?, has_snapped_path = 0, path_source = 'CHORD_FALLBACK' WHERE id = ?;",
                    (json.dumps(pts), row["id"]),
                )
                stats["updated"] += 1
                stats["chord_fallback"] += 1
                continue

            gms_wps = extract_gms_waypoints_for_window(conn, row["start_ts"], row["end_ts"], pad_seconds=0)
            res = resolve_activity_path(
                start_lat=row["latitude"],
                start_lng=row["longitude"],
                end_lat=row["end_lat"],
                end_lng=row["end_lng"],
                activity_type=row["activity_type"] or "",
                gms_waypoints=gms_wps,
                expected_distance_m=row["distance_meters"],
                allow_osrm=allow_osrm,
                cache_conn=cache_conn,
            )

            if not res.points:
                stats["skipped"] += 1
                continue

            conn.execute(
                """
                UPDATE segments
                SET path_points_json = ?,
                    has_snapped_path = ?,
                    path_source = ?
                WHERE id = ?;
                """,
                (json.dumps(res.points), res.has_snapped_path, res.path_source, row["id"]),
            )
            stats["updated"] += 1
            if stats["updated"] % 25 == 0:
                conn.commit()
            key = res.path_source.lower()
            if key in stats:
                stats[key] += 1

            if throttle_s > 0:
                time.sleep(throttle_s)

        conn.commit()
    finally:
        cache_conn.close()
        conn.close()

    return stats


_NON_ROAD_KEYWORDS = ("FLY", "SUBWAY", "TRAIN", "TRAM", "FERRY", "BOAT", "SAIL", "KAYAK")


def _segment_needs_on_demand_snap(seg: Dict[str, object]) -> bool:
    """Returns True if an activity segment is a ground trip with missing, chord, sparse (<=10pt), or legacy car-OSRM geometry."""
    if seg.get("segment_type") != "activity":
        return False
    act_upper = str(seg.get("activity_type") or "").upper()
    if any(k in act_upper for k in _NON_ROAD_KEYWORDS):
        return False
    ps = seg.get("path_source")
    if ps == "VALHALLA_SNAPPED":
        return False
    lat, lng, e_lat, e_lng = seg.get("latitude"), seg.get("longitude"), seg.get("end_lat"), seg.get("end_lng")
    if not (_is_valid_latlng(lat, lng) and _is_valid_latlng(e_lat, e_lng)):
        return False
    chord_m = haversine_distance(float(lat), float(lng), float(e_lat), float(e_lng))  # type: ignore[arg-type]
    rec_m = float(seg.get("distance_meters") or 0.0)  # type: ignore[arg-type]
    if chord_m < 15.0 and rec_m < 30.0:
        return False
    if chord_m > 300_000.0:
        return False
    # Re-snap legacy car-profile OSRM paths
    if ps == "OSRM_SNAPPED":
        return True
    # Check point density
    pts = seg.get("path_points")
    if pts is None and seg.get("path_points_json"):
        try:
            pts = json.loads(str(seg["path_points_json"]))
        except Exception:
            pts = None
    if not isinstance(pts, list) or len(pts) <= 10:
        return True
    return False


def snap_day_segments_on_demand(
    db_path: str,
    segments: List[Dict[str, object]],
    *,
    cache_db_path: str = DEFAULT_CACHE_DB,
    max_workers: int = 4,
    max_segments_per_request: int = 12,
) -> int:
    """
    Upgrades unsnapped, chord, sparse (<=10pt), or legacy car-OSRM ground activities
    for a single day on demand via Valhalla (`bicycle` / `pedestrian` / `auto`),
    persisting results straight back into SQLite + `snapped_routes_cache.db`.

    Automatically no-ops in hermetic/temp test DBs or when `TIMELINE_DISABLE_LIVE_SNAPPING=1`.
    """
    if os.environ.get("TIMELINE_DISABLE_LIVE_SNAPPING") == "1":
        return 0
    norm_db = os.path.abspath(db_path)
    if "/tmp/" in norm_db or "/var/folders/" in norm_db or "hermetic" in norm_db:
        return 0

    candidates = [s for s in segments if _segment_needs_on_demand_snap(s)][:max_segments_per_request]
    if not candidates:
        return 0

    from concurrent.futures import ThreadPoolExecutor

    # Extract any existing sparse points or GMS waypoints to guide Valhalla trace_route
    gms_by_id: Dict[int, List[List[float]]] = {}
    try:
        rconn = sqlite3.connect(f"file:{norm_db}?mode=ro", uri=True, timeout=5.0)
        try:
            for s in candidates:
                sid = int(s["id"])  # type: ignore[arg-type]
                existing_pts: List[List[float]] = []
                if isinstance(s.get("path_points"), list) and len(s["path_points"]) >= 3:  # type: ignore[arg-type]
                    existing_pts = s["path_points"]  # type: ignore[assignment]
                elif s.get("path_points_json"):
                    try:
                        parsed = json.loads(str(s["path_points_json"]))
                        if isinstance(parsed, list) and len(parsed) >= 3:
                            existing_pts = parsed
                    except Exception:
                        pass
                if existing_pts:
                    gms_by_id[sid] = existing_pts
                elif s.get("start_ts") and s.get("end_ts"):
                    gms_by_id[sid] = extract_gms_waypoints_for_window(
                        rconn, float(s["start_ts"]), float(s["end_ts"]), pad_seconds=0  # type: ignore[arg-type]
                    )
        finally:
            rconn.close()
    except Exception:
        pass

    def _resolve_one(seg: Dict[str, object]) -> Tuple[Dict[str, object], Optional[PathResult]]:
        sid = int(seg["id"])  # type: ignore[arg-type]
        try:
            res = resolve_activity_path(
                start_lat=seg.get("latitude"),  # type: ignore[arg-type]
                start_lng=seg.get("longitude"),  # type: ignore[arg-type]
                end_lat=seg.get("end_lat"),  # type: ignore[arg-type]
                end_lng=seg.get("end_lng"),  # type: ignore[arg-type]
                activity_type=str(seg.get("activity_type") or ""),
                gms_waypoints=gms_by_id.get(sid),
                expected_distance_m=float(seg["distance_meters"]) if seg.get("distance_meters") else None,  # type: ignore[arg-type]
                allow_osrm=True,
                cache_db_path=cache_db_path,
            )
            return seg, res
        except Exception:
            return seg, None

    results: List[Tuple[Dict[str, object], Optional[PathResult]]] = []
    with ThreadPoolExecutor(max_workers=min(max_workers, len(candidates))) as pool:
        results = list(pool.map(_resolve_one, candidates))

    updates: List[Tuple[str, int, str, int]] = []
    for seg, res in results:
        if not res or not res.points or res.path_source != "VALHALLA_SNAPPED":
            continue
        pts_json = json.dumps(res.points)
        seg["path_points_json"] = pts_json
        seg["path_points"] = res.points
        seg["has_snapped_path"] = res.has_snapped_path
        seg["path_source"] = res.path_source
        updates.append((pts_json, res.has_snapped_path, res.path_source, int(seg["id"])))  # type: ignore[arg-type]

    if updates:
        try:
            wconn = sqlite3.connect(norm_db, timeout=10.0)
            try:
                wconn.executemany(
                    "UPDATE segments SET path_points_json = ?, has_snapped_path = ?, path_source = ? WHERE id = ?;",
                    updates,
                )
                wconn.commit()
            finally:
                wconn.close()
        except Exception:
            pass

    return len(updates)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Backfill unsnapped activity paths via GMS protobufs + OSRM.")
    parser.add_argument("--db", default=DEFAULT_DB_PATH)
    parser.add_argument("--min-date", default="2026-07-01")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--no-osrm", action="store_true")
    parser.add_argument("--force-resnap-osrm", action="store_true")
    parser.add_argument("--throttle", type=float, default=0.05)
    args = parser.parse_args()

    result = backfill_unsnapped_paths(
        db_path=args.db,
        min_date=args.min_date,
        limit=args.limit,
        allow_osrm=not args.no_osrm,
        force_resnap_osrm=args.force_resnap_osrm,
        throttle_s=args.throttle,
    )
    print(json.dumps(result, indent=2))

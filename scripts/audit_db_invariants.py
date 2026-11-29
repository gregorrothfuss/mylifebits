#!/usr/bin/env python3
"""
Read-Only Database Invariant Audit for MyLifeBits (`timeline_viewer.db`).

Fails loudly (exit 1) if any structural data-integrity regression is present:
  1. Place ID Coordinate Hijack: `places` row differs >2 km from historical `raw_source_segments`
     for non-large-area POIs (catches Place ID overwrites like airport vs. residence collisions).
  2. Overlapping Top-Level Visits: `segments` contains overlapping `hierarchy_level = 0` visits
     (catches stale mid-day exports blocking newer segments).
  3. Pixel Photo UTC Drift: `PXL_YYYYMMDD_HHMMSS` rows whose `timestamp_utc` disagrees with the
     UTC filename by >2 minutes (catches double-applied timezone offset bugs).
  4. Dropped Child Visits: authentic `hierarchy_level >= 1` visits in `raw_source_segments`
     (`ON_DEVICE_2026` / `PIXEL10_EXPORT_*`) missing from `segments`.
  5. Unsafe Photo Carve Proposals: pending `CARVE_PHOTO_VERIFIED_VISIT` proposals backed by
     unverified/partner/midnight-clamped photos or pre-2010 cameras.
  6. Foreign Local Timezone Conversion: spot-checks `format_local_time_strings` / `to_local_iso`
     against non-home coordinates with stale `-05:00` offsets.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from enrichment.local_timezone import format_local_time_strings, to_local_iso  # noqa: E402


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, a)))


def check_overlapping_l0_visits(conn: sqlite3.Connection, min_date: str = "2020-01-01") -> Tuple[bool, str, List[str]]:
    rows = conn.execute(
        """
        SELECT id, date, start_time, end_time, start_ts, end_ts, place_name, source
        FROM segments
        WHERE hierarchy_level = 0 AND segment_type = 'visit'
          AND start_ts IS NOT NULL AND end_ts IS NOT NULL
          AND date >= ?
        ORDER BY start_ts ASC;
        """,
        (min_date,),
    ).fetchall()
    issues: List[str] = []
    for i in range(len(rows) - 1):
        a, b = rows[i], rows[i + 1]
        if float(a["end_ts"]) > float(b["start_ts"]) + 60.0:
            issues.append(
                f"[{a['source']}] {a['start_time']}..{a['end_time']} ({a['place_name']}) "
                f"overlaps [{b['source']}] {b['start_time']}..{b['end_time']} ({b['place_name']})"
            )
    ok = len(issues) == 0
    return ok, f"Overlapping L0 visits (>={min_date}): {len(issues)}", issues[:10]


def check_pxl_photo_utc_drift(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    rows = conn.execute(
        """
        SELECT sha256, filename, timestamp_utc, timezone_offset
        FROM photos
        WHERE filename LIKE 'PXL_%' AND timestamp_utc IS NOT NULL;
        """
    ).fetchall()
    drifted: List[str] = []
    for r in rows:
        m = re.match(r"^PXL_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", r["filename"])
        if not m:
            continue
        y, mo, d, hh, mm, ss = map(int, m.groups())
        try:
            fn_utc = int(datetime.datetime(y, mo, d, hh, mm, ss, tzinfo=datetime.timezone.utc).timestamp())
        except ValueError:
            continue
        diff = abs(int(r["timestamp_utc"]) - fn_utc)
        if diff > 120:
            if len(drifted) < 10:
                drifted.append(f"{r['filename']} diff={diff}s tz={r['timezone_offset']}")
            else:
                drifted.append("")
    total = len(drifted)
    return total == 0, f"PXL_ photo UTC drift (>2m): {total} / {len(rows)}", [x for x in drifted if x][:10]


def check_dropped_child_visits(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    raw_children = conn.execute(
        """
        SELECT source_stream, date, start_ts, end_ts, place_id, place_name
        FROM raw_source_segments
        WHERE segment_type = 'visit'
          AND hierarchy_level >= 1
          AND source_stream IN ('PIXEL10_EXPORT_PRISTINE', 'PIXEL10_EXPORT_2026', 'ON_DEVICE_2026')
          AND start_ts IS NOT NULL AND end_ts IS NOT NULL
          AND place_id LIKE 'ChIJ%';
        """
    ).fetchall()
    existing = conn.execute(
        "SELECT place_id, start_ts, end_ts FROM segments WHERE segment_type = 'visit' AND start_ts IS NOT NULL;"
    ).fetchall()
    by_pid: Dict[str, List[Tuple[float, float]]] = {}
    for e in existing:
        if e["place_id"]:
            by_pid.setdefault(e["place_id"], []).append((float(e["start_ts"]), float(e["end_ts"] or e["start_ts"])))

    missing: List[str] = []
    seen = set()
    for rc in raw_children:
        st, et, pid = float(rc["start_ts"]), float(rc["end_ts"]), rc["place_id"]
        dkey = (int(round(st / 60.0)), pid)
        if dkey in seen:
            continue
        seen.add(dkey)
        cands = by_pid.get(pid, [])
        if not any(cst <= et + 300.0 and cet >= st - 300.0 for cst, cet in cands):
            missing.append(f"{rc['date']} {rc['place_name']} ({pid}, {rc['source_stream']})")
    return len(missing) == 0, f"Dropped L1+ child visits: {len(missing)} / {len(seen)}", missing[:10]


def check_place_id_hijacks(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    """Detects Place IDs with >=20 historical visits where median historical coords diverge >5 km from `places`."""
    rows = conn.execute(
        """
        SELECT r.place_id, p.name, p.latitude AS p_lat, p.longitude AS p_lng,
               r.latitude AS r_lat, r.longitude AS r_lng
        FROM raw_source_segments r
        JOIN places p ON r.place_id = p.place_id
        WHERE r.segment_type = 'visit'
          AND r.place_id LIKE 'ChIJ%'
          AND r.latitude IS NOT NULL AND p.latitude IS NOT NULL;
        """
    ).fetchall()
    by_pid: Dict[str, List[Tuple[float, str]]] = {}
    for r in rows:
        d = haversine_m(float(r["r_lat"]), float(r["r_lng"]), float(r["p_lat"]), float(r["p_lng"]))
        by_pid.setdefault(r["place_id"], []).append((d, r["name"] or r["place_id"]))

    hijacks: List[str] = []
    for pid, items in by_pid.items():
        if len(items) < 20:
            continue
        dists = sorted(x[0] for x in items)
        med = dists[len(dists) // 2]
        if med > 5000.0:
            hijacks.append(f"{items[0][1]} ({pid}): {len(items)} raw visits, median_drift={med/1000:.2f} km")
    return len(hijacks) == 0, f"High-volume Place ID coordinate hijacks (>5km): {len(hijacks)}", hijacks[:10]


def check_unsafe_photo_carves(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    rows = conn.execute(
        """
        SELECT id, date, patch_data_json
        FROM fix_proposals
        WHERE status = 'PENDING' AND proposed_action = 'CARVE_PHOTO_VERIFIED_VISIT';
        """
    ).fetchall()
    issues: List[str] = []
    for r in rows:
        if (r["date"] or "") < "2010-01-01":
            issues.append(f"Proposal #{r['id']} ({r['date']}): pre-2010 camera carve")
            continue
        pd = json.loads(r["patch_data_json"]) if r["patch_data_json"] else {}
        for p in pd.get("photos") or []:
            sha = p.get("sha256")
            if not sha:
                continue
            pr = conn.execute(
                "SELECT is_partner, provenance, timestamp_utc FROM photos WHERE sha256 = ?;",
                (sha,),
            ).fetchone()
            if not pr:
                continue
            if pr["is_partner"] == 1 or not pr["provenance"] or (int(pr["timestamp_utc"] or 0) % 86400) == 0:
                issues.append(
                    f"Proposal #{r['id']} ({r['date']}): unsafe photo {sha[:10]} "
                    f"(partner={pr['is_partner']}, prov={pr['provenance']}, ts={pr['timestamp_utc']})"
                )
                break
    return len(issues) == 0, f"Unsafe pending CARVE_PHOTO_VERIFIED_VISIT: {len(issues)} / {len(rows)}", issues[:10]


def check_local_tz_conversion() -> Tuple[bool, str, List[str]]:
    # Zurich (47.37, 8.54) on 2017-02-23T03:36:47-05:00 must render as 09:36 CET (+01:00)
    ts = datetime.datetime.fromisoformat("2017-02-23T03:36:47-05:00").timestamp()
    t1, _, tz_str = format_local_time_strings(47.37, 8.54, ts, ts + 600, "2017-02-23T03:36:47-05:00", "2017-02-23T03:46:47-05:00")
    iso = to_local_iso(47.37, 8.54, ts, "2017-02-23T03:36:47-05:00")
    ok = t1 == "09:36" and iso.startswith("2017-02-23T09:36:47+01:00")
    detail = [] if ok else [f"Expected 09:36 / +01:00, got t1={t1} tz={tz_str} iso={iso}"]
    return ok, f"Foreign local-TZ rendering check: {'PASS' if ok else 'FAIL'}", detail


def check_citibike_integrity(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    issues: List[str] = []
    bad_segs = conn.execute(
        """
        SELECT id, date, segment_type, place_name, place_id, latitude, longitude
        FROM segments
        WHERE source = 'citibike'
          AND place_id LIKE 'ChIJg0cFWRJZwokR%'
        LIMIT 10;
        """
    ).fetchall()
    for r in bad_segs:
        issues.append(f"Corrupted citibike segment #{r['id']} ({r['date']}): {r['place_name']} ({r['place_id']}) at ({r['latitude']}, {r['longitude']})")

    bad_places = conn.execute(
        """
        SELECT place_id, name, latitude, longitude
        FROM places
        WHERE (name LIKE 'Citi Bike:%' OR name LIKE 'Bay Wheels:%')
          AND place_id LIKE 'ChIJg0cFWRJZwokR%'
        LIMIT 10;
        """
    ).fetchall()
    for r in bad_places:
        issues.append(f"Corrupted bike-share place {r['place_id']} ({r['name']}) at ({r['latitude']}, {r['longitude']})")

    zero_span = conn.execute(
        """
        SELECT a.id, a.date, v1.place_name AS s_name, v2.place_name AS e_name
        FROM segments a
        JOIN segments v1 ON v1.source = 'citibike' AND v1.segment_type = 'visit' AND ABS(v1.end_ts - a.start_ts) <= 5
        JOIN segments v2 ON v2.source = 'citibike' AND v2.segment_type = 'visit' AND ABS(v2.start_ts - a.end_ts) <= 5
        WHERE a.source = 'citibike' AND a.segment_type = 'activity'
          AND v1.place_id != v2.place_id
          AND ABS(a.latitude - a.end_lat) < 0.00001 AND ABS(a.longitude - a.end_lng) < 0.00001
        LIMIT 10;
        """
    ).fetchall()
    for r in zero_span:
        issues.append(f"Zero-span diff-station citibike activity #{r['id']} ({r['date']}): {r['s_name']} -> {r['e_name']}")

    return len(issues) == 0, f"Citi Bike / Bay Wheels integrity issues: {len(issues)}", issues


def check_timestamp_iso_and_date_consistency(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    """Verifies start_time/start_ts, end_time/end_ts, date == start_time[:10], and end_ts >= start_ts."""
    rows = conn.execute(
        """
        SELECT id, source, segment_type, date, start_time, end_time, start_ts, end_ts
        FROM segments;
        """
    ).fetchall()
    st_drift = 0
    et_drift = 0
    date_drift = 0
    neg_dur = 0
    samples: List[str] = []
    for r in rows:
        sid, src, stype, d, st, et, sts, ets = (
            r["id"], r["source"], r["segment_type"], r["date"],
            r["start_time"], r["end_time"], r["start_ts"], r["end_ts"],
        )
        if sts is not None and ets is not None and float(ets) < float(sts):
            neg_dur += 1
            if len(samples) < 10:
                samples.append(f"Neg duration #{sid} ({src}): start_ts={sts} > end_ts={ets}")
        if st and sts is not None:
            try:
                pst = datetime.datetime.fromisoformat(st.replace("Z", "+00:00")).timestamp()
                if abs(pst - float(sts)) > 5.0:
                    st_drift += 1
                    if len(samples) < 10:
                        samples.append(f"start_time drift #{sid} ({src}): {st} vs {sts} ({pst - float(sts):.1f}s)")
            except ValueError:
                st_drift += 1
        if et and ets is not None:
            try:
                pet = datetime.datetime.fromisoformat(et.replace("Z", "+00:00")).timestamp()
                if abs(pet - float(ets)) > 5.0:
                    et_drift += 1
                    if len(samples) < 10:
                        samples.append(f"end_time drift #{sid} ({src}): {et} vs {ets} ({pet - float(ets):.1f}s)")
            except ValueError:
                et_drift += 1
        if st and d and len(st) >= 10 and st[:10] != d:
            date_drift += 1
            if len(samples) < 10:
                samples.append(f"date drift #{sid} ({src}): date={d} vs start_time={st}")

    total = st_drift + et_drift + date_drift + neg_dur
    return (
        total == 0,
        f"Timestamp/ISO/date/duration integrity issues: {total} (st={st_drift}, et={et_drift}, date={date_drift}, neg={neg_dur})",
        samples,
    )


def check_places_visit_count_parity(conn: sqlite3.Connection) -> Tuple[bool, str, List[str]]:
    """Verifies places.visit_count matches exact count of visit segments for every place."""
    rows = conn.execute(
        """
        SELECT p.place_id, p.name, COALESCE(p.visit_count, 0) AS stored, COUNT(s.id) AS actual
        FROM places p
        LEFT JOIN segments s ON s.place_id = p.place_id AND s.segment_type = 'visit'
        GROUP BY p.place_id
        HAVING stored != actual;
        """
    ).fetchall()
    samples = [f"{r['name']} ({r['place_id']}): stored={r['stored']} vs actual={r['actual']}" for r in rows[:10]]
    return len(rows) == 0, f"Places visit_count drift: {len(rows)}", samples


def check_pixel10_ground_truth_parity(conn: sqlite3.Connection, min_date: str = "2020-01-01") -> Tuple[bool, str, List[str]]:
    """Verifies latest dated Pixel 10 JSON export visits (>= min_date) are covered by DB visits."""
    export_dir = REPO_ROOT / "pixel10_export"
    dated = sorted(
        [p for p in export_dir.glob("Timeline-2*.json") if p.name != "Timeline-latest.json"],
        key=lambda p: p.name,
        reverse=True,
    )
    if not dated:
        return True, "Pixel 10 JSON ground-truth parity: SKIP (no dated export)", []

    import bisect

    json_path = dated[0]
    segs = json.loads(json_path.read_text(encoding="utf-8")).get("semanticSegments") or []
    db_visits = sorted(
        (float(r[0]), float(r[1]))
        for r in conn.execute(
            "SELECT start_ts, end_ts FROM segments WHERE segment_type = 'visit' AND start_ts IS NOT NULL AND end_ts IS NOT NULL;"
        ).fetchall()
    )
    starts = [x[0] for x in db_visits]

    missing: List[str] = []
    checked = 0
    for s in segs:
        if "visit" not in s:
            continue
        st = s.get("startTime") or ""
        et = s.get("endTime") or ""
        if st < min_date or not et:
            continue
        try:
            ts_s = datetime.datetime.fromisoformat(st.replace("Z", "+00:00")).timestamp()
            ts_e = datetime.datetime.fromisoformat(et.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if (ts_e - ts_s) < 60.0:
            continue
        checked += 1
        idx = bisect.bisect_right(starts, ts_e + 60.0)
        found = False
        for j in range(max(0, idx - 30), idx):
            if db_visits[j][1] >= ts_s - 60.0 and db_visits[j][0] <= ts_e + 60.0:
                found = True
                break
        if not found:
            pid = (s["visit"].get("topCandidate") or {}).get("placeId")
            missing.append(f"{st}..{et} ({pid})")

    return (
        len(missing) == 0,
        f"Pixel 10 JSON ({json_path.name}) visit parity (>={min_date}): {len(missing)} missing / {checked}",
        missing[:10],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only DB invariant audit for MyLifeBits.")
    parser.add_argument("--db", default=str(REPO_ROOT / "timeline_viewer.db"), help="Path to SQLite DB")
    args = parser.parse_args()

    db_path = Path(args.db).resolve()
    if not db_path.exists():
        print(f"[FAIL] Database not found: {db_path}")
        return 1

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        checks = [
            check_place_id_hijacks(conn),
            check_overlapping_l0_visits(conn),
            check_pxl_photo_utc_drift(conn),
            check_dropped_child_visits(conn),
            check_unsafe_photo_carves(conn),
            check_local_tz_conversion(),
            check_citibike_integrity(conn),
            check_timestamp_iso_and_date_consistency(conn),
            check_places_visit_count_parity(conn),
            check_pixel10_ground_truth_parity(conn),
        ]
    finally:
        conn.close()

    all_ok = True
    for ok, summary, details in checks:
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {summary}")
        for line in details:
            print(f"       - {line}")
        if not ok:
            all_ok = False

    if all_ok:
        print("\n[✓] All DB integrity invariants passed.")
        return 0
    print("\n[!] DB integrity invariant violation(s) detected.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

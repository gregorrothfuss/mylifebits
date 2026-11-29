#!/usr/bin/env python3
"""
scripts/restore_citibike_wiped_visits.py

Restores authentic baseline visits from `pixel10_export/Timeline-latest.json` that were
truncated or deleted by the legacy Citi Bike monotonic sweep when a real visit started or
ended within 1-120 seconds of a 15-second Citi Bike dock visit.

Guarantees:
1. Fresh GeoJSON Supremacy: Reads unmodified authentic `pixel10_export/Timeline-latest.json`.
2. Zero L0 Overlaps: Subtracts all existing L0 visits and Citi Bike ride windows from each
   restored visit so restored segments fit cleanly between dock stops with zero overlaps.
3. Zero Synthetic Entities: Resolves place metadata from `places` (never minting fake IDs).
4. Respects USER_EDIT / USER_MANUAL: Skips any window overlapping user-edited segments.
"""

from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

WORKSPACE = Path(__file__).resolve().parent.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

from db import get_db_connection
from enrichment.local_timezone import get_timezone_name
from scripts.sync_citibike import refresh_place_metrics

TIMELINE_DB = WORKSPACE / "timeline_viewer.db"


def _resolve_latest_baseline_json() -> Path:
    export_dir = WORKSPACE / "pixel10_export"
    dated = sorted(
        [p for p in export_dir.glob("Timeline-*.json") if p.name != "Timeline-latest.json"],
        key=lambda p: p.name,
        reverse=True,
    )
    return dated[0] if dated else (export_dir / "Timeline-latest.json")


BASELINE_JSON = _resolve_latest_baseline_json()


def parse_latlng_str(s: Optional[str]) -> Tuple[Optional[float], Optional[float]]:
    if not s:
        return None, None
    cleaned = s.replace("°", "").strip()
    parts = [p.strip() for p in cleaned.split(",")]
    if len(parts) != 2:
        return None, None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None, None


def subtract_intervals(
    start: float, end: float, blockers: List[Tuple[float, float]]
) -> List[Tuple[float, float]]:
    """Return sub-intervals of [start, end] not covered by any blocker."""
    cur = [(start, end)]
    for bs, be in sorted(blockers):
        if be <= start or bs >= end:
            continue
        nxt: List[Tuple[float, float]] = []
        for a, b in cur:
            if be <= a or bs >= b:
                nxt.append((a, b))
            else:
                if bs > a:
                    nxt.append((a, bs))
                if be < b:
                    nxt.append((be, b))
        cur = nxt
        if not cur:
            break
    return cur


def main() -> int:
    parser = argparse.ArgumentParser(description="Restore baseline visits wiped by legacy Citi Bike sweep.")
    parser.add_argument("--dry-run", action="store_true", help="Report what would be restored without writing to DB.")
    parser.add_argument("--date", help="Optional single YYYY-MM-DD date to restore.")
    args = parser.parse_args()

    if not BASELINE_JSON.exists():
        print(f"[!] Missing baseline JSON: {BASELINE_JSON}")
        return 1

    print(f"[*] Loading authentic baseline: {BASELINE_JSON.name}")
    data = json.loads(BASELINE_JSON.read_text(encoding="utf-8"))
    semantic_segments = data.get("semanticSegments") or []

    conn = get_db_connection(str(TIMELINE_DB))
    cur = conn.cursor()

    # Load places lookup
    places_map: Dict[str, Dict[str, Any]] = {}
    for r in cur.execute("SELECT place_id, name, address, category, city, semantic_type, latitude, longitude FROM places"):
        places_map[str(r["place_id"])] = dict(r)

    # Load existing L0 visits, citibike segments, and user edits for fast overlap checks
    non_cb_visits = sorted(
        cur.execute(
            "SELECT id, start_ts, end_ts, place_id, source FROM segments WHERE segment_type='visit' AND source != 'citibike'"
        ).fetchall(),
        key=lambda x: float(x["start_ts"]),
    )
    non_cb_starts = [float(r["start_ts"]) for r in non_cb_visits]

    cb_segs = sorted(
        cur.execute("SELECT start_ts, end_ts FROM segments WHERE source = 'citibike'").fetchall(),
        key=lambda x: float(x[0]),
    )
    cb_starts = [float(r[0]) for r in cb_segs]

    l0_blockers = sorted(
        (float(r[0]), float(r[1]))
        for r in cur.execute(
            """
            SELECT start_ts, end_ts FROM segments
            WHERE (segment_type = 'visit' AND hierarchy_level = 0)
               OR source = 'citibike'
            """
        ).fetchall()
    )
    l0_blocker_starts = [float(r[0]) for r in l0_blockers]

    user_edits = sorted(
        cur.execute(
            "SELECT start_ts, end_ts FROM segments WHERE source IN ('USER_EDIT', 'USER_MANUAL')"
        ).fetchall(),
        key=lambda x: float(x[0]),
    )
    user_edit_starts = [float(r[0]) for r in user_edits]

    restored_visits = 0
    restored_segments = 0
    removed_stubs = 0
    touched_pids: set[str] = set()
    sample_restored: List[str] = []

    for seg in semantic_segments:
        if "visit" not in seg:
            continue
        st_iso = seg.get("startTime")
        et_iso = seg.get("endTime")
        if not st_iso or not et_iso:
            continue
        if args.date and not (st_iso.startswith(args.date) or et_iso.startswith(args.date)):
            continue
        st_ts = datetime.fromisoformat(st_iso).timestamp()
        et_ts = datetime.fromisoformat(et_iso).timestamp()
        if (et_ts - st_ts) < 120.0:
            continue

        # Skip if already covered >= 40% by an existing non-citibike visit
        idx = bisect.bisect_left(non_cb_starts, st_ts - 86400.0)
        covered = False
        stub_ids: List[int] = []
        for j in range(max(0, idx - 5), len(non_cb_visits)):
            v = non_cb_visits[j]
            vs, ve = float(v["start_ts"]), float(v["end_ts"])
            if vs > et_ts + 60.0:
                break
            ov = min(et_ts, ve) - max(st_ts, vs)
            if ov > 0:
                if (ov / (et_ts - st_ts)) >= 0.40:
                    covered = True
                    break
                if (ve - vs) < 120.0:
                    stub_ids.append(int(v["id"]))
        if covered:
            continue

        # Only target visits that actually overlapped a citibike segment (legacy sweep casualties)
        cidx = bisect.bisect_left(cb_starts, st_ts - 3600.0)
        overlaps_cb = False
        for j in range(max(0, cidx - 5), len(cb_segs)):
            cs, ce = float(cb_segs[j][0]), float(cb_segs[j][1])
            if cs > et_ts + 60.0:
                break
            if cs < et_ts and ce > st_ts:
                overlaps_cb = True
                break
        if not overlaps_cb:
            continue

        # Respect user edits
        uidx = bisect.bisect_left(user_edit_starts, st_ts - 3600.0)
        touches_user_edit = False
        for j in range(max(0, uidx - 3), len(user_edits)):
            us, ue = float(user_edits[j][0]), float(user_edits[j][1])
            if us > et_ts:
                break
            if us < et_ts and ue > st_ts:
                touches_user_edit = True
                break
        if touches_user_edit:
            continue

        # Collect all L0 blockers overlapping [st_ts, et_ts] (excluding tiny stubs we will replace)
        bidx = bisect.bisect_left(l0_blocker_starts, st_ts - 86400.0)
        blockers: List[Tuple[float, float]] = []
        for j in range(max(0, bidx - 5), len(l0_blockers)):
            bs, be = float(l0_blockers[j][0]), float(l0_blockers[j][1])
            if bs > et_ts:
                break
            if be > st_ts and bs < et_ts:
                blockers.append((bs, be))

        # Subtract blockers cleanly so we create ZERO L0 overlaps
        pieces = [(a, b) for a, b in subtract_intervals(st_ts, et_ts, blockers) if (b - a) >= 120.0]
        if not pieces:
            continue

        tc = seg["visit"].get("topCandidate") or {}
        pid = tc.get("placeId")
        lat, lng = parse_latlng_str((tc.get("placeLocation") or {}).get("latLng"))
        pinfo = places_map.get(str(pid)) if pid else None
        if pinfo:
            pname = pinfo["name"]
            paddr = pinfo["address"]
            pcat = pinfo["category"] or "Other / POI"
            pcity = pinfo["city"]
            psem = pinfo["semantic_type"] or tc.get("semanticType") or "UNKNOWN"
            if lat is None:
                lat = pinfo["latitude"]
            if lng is None:
                lng = pinfo["longitude"]
        else:
            pname = tc.get("semanticType") or "Visited Place"
            paddr = None
            pcat = "Other / POI"
            pcity = None
            psem = tc.get("semanticType") or "UNKNOWN"

        tz_name = get_timezone_name(lat, lng) if (lat is not None and lng is not None) else "America/New_York"
        tz = ZoneInfo(tz_name or "America/New_York")

        restored_visits += 1
        if len(sample_restored) < 15:
            sample_restored.append(
                f"  {st_iso[:10]} {st_iso[11:19]}..{et_iso[11:19]} ({round((et_ts-st_ts)/60.0,1)}m) {pname} -> {len(pieces)} piece(s)"
            )

        if args.dry_run:
            restored_segments += len(pieces)
            continue

        for sid in stub_ids:
            cur.execute("DELETE FROM segments WHERE id = ?", (sid,))
            removed_stubs += 1

        for a, b in pieces:
            dt_a = datetime.fromtimestamp(a, tz=tz)
            dt_b = datetime.fromtimestamp(b, tz=tz)
            cur.execute(
                """
                INSERT INTO segments (
                    segment_type, activity_type, place_id, place_name, place_address,
                    start_ts, end_ts, duration_minutes, latitude, longitude,
                    source, category, semantic_type, city, date, year, month, day, start_time, end_time
                ) VALUES ('visit', NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'PIXEL10_EXPORT_2026', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid, pname, paddr,
                    a, b, round((b - a) / 60.0, 2),
                    lat, lng,
                    pcat, psem, pcity,
                    dt_a.strftime("%Y-%m-%d"), dt_a.year, dt_a.month, dt_a.day,
                    dt_a.isoformat(timespec="seconds"), dt_b.isoformat(timespec="seconds"),
                ),
            )
            # Also add newly inserted piece to l0_blockers to guard against any baseline self-overlap
            bisect.insort(l0_blockers, (a, b))
            bisect.insort(l0_blocker_starts, a)
            restored_segments += 1
            if pid:
                touched_pids.add(str(pid))

    if not args.dry_run:
        if touched_pids:
            refresh_place_metrics(conn, touched_pids)
        conn.commit()
    conn.close()

    mode = "DRY-RUN" if args.dry_run else "RESTORED"
    print(f"[✓] {mode}: {restored_visits} baseline visits -> {restored_segments} non-overlapping segments (removed {removed_stubs} <2m stubs).")
    if sample_restored:
        print("Sample restored visits:")
        for line in sample_restored:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Repeatable post-sync integrity & parity gate for MyLifeBits.

Verifies zero silent corruption between Pixel 8a's extracted `odlh-storage.db`,
`timeline_viewer.db`, and (optionally) a fresh Pixel 10 `Timeline-*.json` export.
Exits 0 on clean pass, non-zero on any invariant violation.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import json
import sqlite3
import struct
import sys
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from breadcrumbs import decode_protobuf_fields


def verify_odlh_vs_master(odlh_path: Path, db_path: Path) -> list[str]:
    errors: list[str] = []
    if not odlh_path.exists():
        return [f"Missing ODLH database: {odlh_path}"]

    m = sqlite3.connect(db_path)
    o = sqlite3.connect(odlh_path)

    # 1. SQLite integrity
    ic = m.execute("PRAGMA integrity_check;").fetchone()[0]
    if ic != "ok":
        errors.append(f"timeline_viewer.db PRAGMA integrity_check failed: {ic}")

    # 2. Watermark used by sync_from_prod_via_pixel8.py (anchored strictly to TAKEOUT_2024)
    wm_row = m.execute(
        "SELECT MAX(end_ts) FROM segments WHERE source = 'TAKEOUT_2024';"
    ).fetchone()
    since_ts = float(wm_row[0]) if wm_row and wm_row[0] else 0.0

    odlh_rows = o.execute(
        """
        SELECT segment_id, segment_type, start_timestamp_seconds, end_timestamp_seconds, semantic_segment
        FROM semantic_segment_table
        WHERE segment_type IN (1, 2) AND end_timestamp_seconds >= ?
        ORDER BY start_timestamp_seconds ASC;
        """,
        (since_ts,),
    ).fetchall()

    db_rows = m.execute(
        """
        SELECT source_key, segment_type, start_ts, end_ts, place_id, place_name, city
        FROM segments
        WHERE source = 'ON_DEVICE_2026' AND end_ts >= ?;
        """,
        (since_ts,),
    ).fetchall()

    cb_acts = m.execute(
        "SELECT start_ts, end_ts FROM segments WHERE source = 'citibike' AND segment_type = 'activity' AND end_ts >= ?;",
        (since_ts,),
    ).fetchall()

    db_by_key = {r[0]: r for r in db_rows if r[0]}
    missing_keys = 0
    pid_mismatches = 0
    for seg_id, seg_type, s_ts, e_ts, blob in odlh_rows:
        db_row = db_by_key.get(seg_id)
        if not db_row:
            # Activity segments intentionally superseded by canonical Citi Bike rides satisfy parity.
            if seg_type == 2 and any(cs < e_ts + 30 and ce > s_ts - 30 for cs, ce in cb_acts):
                continue
            missing_keys += 1
            continue
        if seg_type == 1:
            top = decode_protobuf_fields(blob)
            payload = decode_protobuf_fields(top[3][0][1]) if 3 in top else {}
            vd = decode_protobuf_fields(payload[1][0][1]) if 1 in payload else {}
            cand = decode_protobuf_fields(vd[4][0][1]) if 4 in vd else {}
            pid = None
            if 1 in cand:
                fid = decode_protobuf_fields(cand[1][0][1])
                if 1 in fid and 2 in fid:
                    fp = struct.unpack("<Q", fid[1][0][1])[0]
                    cid = struct.unpack("<Q", fid[2][0][1])[0]
                    pid = base64.urlsafe_b64encode(struct.pack("<BBBQBQ", 0x0A, 0x12, 0x09, cid, 0x11, fp)).decode().rstrip("=")
            if pid and db_row[4] != pid:
                pid_mismatches += 1

    if missing_keys > 0:
        errors.append(f"ODLH -> master parity failure: {missing_keys} ODLH segments missing from timeline_viewer.db")
    if pid_mismatches > 0:
        errors.append(f"ODLH -> master parity failure: {pid_mismatches} visit place_id mismatches")

    # 3. Unresolved 'Location' visits & invisible visit_count=0 synced places
    loc_cnt = m.execute(
        "SELECT COUNT(*) FROM segments WHERE source='ON_DEVICE_2026' AND segment_type='visit' AND (place_name IS NULL OR place_name='' OR place_name='Location');"
    ).fetchone()[0]
    if loc_cnt > 0:
        errors.append(f"Unresolved 'Location' visits in ON_DEVICE_2026: {loc_cnt}")

    zero_vc = m.execute(
        """
        SELECT COUNT(DISTINCT s.place_id)
        FROM segments s
        JOIN places p ON s.place_id = p.place_id
        WHERE s.source='ON_DEVICE_2026' AND s.segment_type='visit' AND COALESCE(p.visit_count, 0) = 0;
        """
    ).fetchone()[0]
    if zero_vc > 0:
        errors.append(f"Invisible synced places (visit_count=0 in places table): {zero_vc}")

    m.close()
    o.close()
    return errors


def verify_json_ground_truth(json_path: Path, odlh_path: Path, since_date: str = "2026-10-01") -> list[str]:
    """Optional ground-truth check comparing Pixel 10 JSON export vs Pixel 8a odlh-storage.db."""
    errors: list[str] = []
    with open(json_path, "r", encoding="utf-8") as f:
        segs = json.load(f).get("semanticSegments", [])

    o = sqlite3.connect(odlh_path)
    odlh_starts = [
        (r[0], r[1])
        for r in o.execute(
            "SELECT start_timestamp_seconds, end_timestamp_seconds FROM semantic_segment_table WHERE segment_type = 1;"
        ).fetchall()
    ]
    o.close()

    by_bucket: dict[int, list[tuple[int, int]]] = {}
    for s, e in odlh_starts:
        b = s // 300
        for k in (b - 1, b, b + 1):
            by_bucket.setdefault(k, []).append((s, e))

    missing = 0
    for seg in segs:
        if "visit" not in seg:
            continue
        st = seg.get("startTime", "")
        if st < since_date:
            continue
        sts = int(datetime.datetime.fromisoformat(st.replace("Z", "+00:00")).timestamp())
        if not any(abs(s - sts) <= 120 for s, _ in by_bucket.get(sts // 300, [])):
            missing += 1

    if missing > 0:
        errors.append(f"Pixel 10 JSON vs ODLH drift since {since_date}: {missing} visits missing from odlh-storage.db")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify MyLifeBits sync integrity & parity.")
    parser.add_argument("--db", default=str(WORKSPACE_DIR / "timeline_viewer.db"))
    parser.add_argument("--odlh", default=str(WORKSPACE_DIR / "pixel8_extracted" / "odlh-storage.db"))
    parser.add_argument("--json", help="Optional Pixel 10 Timeline-*.json for ground-truth drift check")
    args = parser.parse_args()

    errors = verify_odlh_vs_master(Path(args.odlh), Path(args.db))
    if args.json:
        errors.extend(verify_json_ground_truth(Path(args.json), Path(args.odlh)))

    if errors:
        print("[FAIL] Sync integrity gate failed:")
        for e in errors:
            print(f"  - {e}")
        return 1

    print("[✓] Sync integrity gate PASSED (0 missing segments, 0 PID mismatches, 0 unresolved Locations, 0 invisible places).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

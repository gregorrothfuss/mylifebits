"""
Place Catalog & Segment Deduplication Engine.
Merges duplicate places sharing identical name & coordinates, re-links segments, and cleans orphan records.
"""

import sqlite3
import os
import sys

from db import get_db_connection
from enrichment.place_aggregates import recompute_place_aggregates, relink_place_references

DEFAULT_DB_PATH = "timeline_viewer.db"

def deduplicate_places_and_segments(db_path: str = DEFAULT_DB_PATH):
    print("🚀 Starting Places Catalog Deduplication...")
    conn = get_db_connection(db_path)
    c = conn.cursor()

    # 1. Deduplicate places sharing same name and very close coordinates (within ~11m, round(..., 4))
    c.execute("""
    SELECT name, round(latitude, 4) as lat_r, round(longitude, 4) as lng_r, count(*) as cnt, group_concat(place_id) as pids
    FROM places
    WHERE name IS NOT NULL AND name != '' AND name NOT IN ('Saved Location', 'Location', 'Home', 'Work', 'Verified Place')
    GROUP BY name, round(latitude, 4), round(longitude, 4)
    HAVING count(*) > 1;
    """)
    dup_groups = [dict(r) for r in c.fetchall()]

    merged_count = 0
    for g in dup_groups:
        pid_list = g['pids'].split(',')
        # Pick best canonical place_id: prefer real ChIJ ID over synthetic ChIJAAAA...
        canonical_pid = pid_list[0]
        for p in pid_list:
            if 'AAAAAAAA' not in p and len(p) > 15:
                canonical_pid = p
                break

        other_pids = [p for p in pid_list if p != canonical_pid]
        for op in other_pids:
            # Atomically migrate all references across segments, poi_reviews, photos, raw_source_segments, place_aliases
            relink_place_references(conn, op, canonical_pid, delete_old=True)
            merged_count += 1

    # 2. Recalculate true visit_count & visit aggregates for all places
    recompute_place_aggregates(conn)

    # 3. Clean up exact duplicate non-user-edited segments sharing identical key + place_id + hierarchy_level
    c.execute("""
    DELETE FROM segments
    WHERE source NOT IN ('USER_MANUAL', 'USER_EDIT')
      AND id NOT IN (
        SELECT min(id)
        FROM segments
        GROUP BY date, start_ts, end_ts, COALESCE(place_id, ''), COALESCE(activity_type, ''), segment_type, hierarchy_level
    );
    """)
    deleted_dup_segs = c.rowcount

    conn.commit()
    conn.close()

    print(f"[✓] Successfully merged {merged_count} duplicate places into canonical records.")
    print(f"[✓] Cleaned {deleted_dup_segs} duplicate time-overlapping segments.")
    return {"merged_places": merged_count, "deleted_dup_segments": deleted_dup_segs}

if __name__ == "__main__":
    deduplicate_places_and_segments()

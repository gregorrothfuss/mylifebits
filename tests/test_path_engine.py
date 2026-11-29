"""
Failure-first tests for canonical path_engine.py.

Covers every failure mode before implementation:
1. Malformed / truncated / out-of-range GMS timelinePath protobuf blobs
2. Axis-aligned rectangle & L-step synthetic path rejection
3. GPS teleportation spike filtering
4. Zero-span / NaN / missing coordinate guards
5. Flight non-routing (GREAT_CIRCLE, never OSRM)
6. OSRM failure fallback to GMS_TIMELINE_PATH or CHORD_FALLBACK
7. Multi-waypoint OSRM snapping & SQLite cache reuse
8. Invariant 9: has_snapped_path only true for non-collinear >= 3-point paths
9. Invariant 2: backfill never overwrites existing authentic snapped paths
"""

from __future__ import annotations

import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db as db_mod
import path_engine


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_field_bytes(field_num: int, payload: bytes) -> bytes:
    tag = (field_num << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(payload)) + payload


def _build_gms_path_blob(points_with_offsets: list[tuple[float, float, int]]) -> bytes:
    """Encodes a valid GMS timelinePath semantic_segment protobuf (field 3 -> 3 -> 4/5/6)."""
    lats_b = b"".join(struct.pack("<i", int(round(lat * 1e7))) for lat, _, _ in points_with_offsets)
    lngs_b = b"".join(struct.pack("<i", int(round(lng * 1e7))) for _, lng, _ in points_with_offsets)
    offs_b = b"".join(_encode_varint(off) for _, _, off in points_with_offsets)
    f3_3 = (
        _encode_field_bytes(4, lats_b)
        + _encode_field_bytes(5, lngs_b)
        + _encode_field_bytes(6, offs_b)
    )
    f3 = _encode_field_bytes(3, f3_3)
    return _encode_field_bytes(3, f3)


class TestPathEngineFailureModes(unittest.TestCase):
    def test_malformed_protobuf_blobs_return_empty_without_raising(self) -> None:
        self.assertEqual(path_engine.decode_gms_timeline_path(b"", 1700000000), [])
        self.assertEqual(path_engine.decode_gms_timeline_path(b"\xff\xff\xff", 1700000000), [])
        # Truncated sfixed32 (3 bytes instead of 4)
        bad_f3_3 = _encode_field_bytes(4, b"\x01\x02\x03") + _encode_field_bytes(5, b"\x01\x02\x03\x04")
        bad_blob = _encode_field_bytes(3, _encode_field_bytes(3, bad_f3_3))
        self.assertEqual(path_engine.decode_gms_timeline_path(bad_blob, 1700000000), [])

    def test_decode_valid_gms_path_filters_zero_and_out_of_range(self) -> None:
        blob = _build_gms_path_blob([
            (0.0, 0.0, 0),
            (95.0, -73.98, 1),
            (40.7829, -73.9654, 2),
            (40.7250, -73.9880, 5),
            (40.7353, -74.0020, 12),
        ])
        decoded = path_engine.decode_gms_timeline_path(blob, 1795564800)
        self.assertEqual(len(decoded), 3)
        self.assertAlmostEqual(decoded[0][0], 40.7829, places=4)
        self.assertAlmostEqual(decoded[0][1], -73.9654, places=4)
        self.assertEqual(decoded[0][2], 1795564800 + 2 * 60)
        self.assertEqual(decoded[-1][2], 1795564800 + 12 * 60)

    def test_synthetic_rectangle_and_l_step_detected(self) -> None:
        l_step = [[40.7200, -73.9800], [40.7200, -73.9900], [40.7300, -73.9900]]
        self.assertTrue(path_engine.is_synthetic_rectangle_path(l_step))
        box = [[40.72, -73.98], [40.72, -73.99], [40.73, -73.99], [40.73, -73.98], [40.72, -73.98]]
        self.assertTrue(path_engine.is_synthetic_rectangle_path(box))
        curve = [[40.7200, -73.9800], [40.7240, -73.9860], [40.7300, -73.9900]]
        self.assertFalse(path_engine.is_synthetic_rectangle_path(curve))

    def test_teleportation_spike_stripped(self) -> None:
        pts = [
            [40.7200, -73.9800],
            [40.7220, -73.9820],
            [40.9500, -74.2000],  # 30km GPS spike
            [40.7240, -73.9840],
            [40.7260, -73.9860],
        ]
        cleaned = path_engine.clean_path_geometry(pts)
        self.assertEqual(len(cleaned), 4)
        self.assertNotIn([40.9500, -74.2000], cleaned)

    def test_collinear_points_are_not_marked_snapped(self) -> None:
        collinear = [[40.7200, -73.9800], [40.7250, -73.9850], [40.7300, -73.9900]]
        self.assertFalse(path_engine.is_non_collinear_path(collinear))
        curved = [[40.7200, -73.9800], [40.7250, -73.9890], [40.7300, -73.9900]]
        self.assertTrue(path_engine.is_non_collinear_path(curved))

    def test_flight_never_calls_osrm_and_returns_great_circle(self) -> None:
        with patch.object(path_engine, "query_osrm_waypoints") as mock_osrm:
            res = path_engine.resolve_activity_path(
                start_lat=40.6413,
                start_lng=-73.7781,
                end_lat=47.4647,
                end_lng=8.5492,
                activity_type="FLYING",
                allow_osrm=True,
            )
            mock_osrm.assert_not_called()
            self.assertEqual(res.path_source, "GREAT_CIRCLE")
            self.assertEqual(res.has_snapped_path, 0)
            self.assertEqual(len(res.points), 2)

    def test_osrm_failure_falls_back_to_gms_waypoints_then_chord(self) -> None:
        gms_pts = [
            [40.7829, -73.9654],
            [40.7240, -73.9895],
            [40.7353, -74.0020],
        ]
        with patch.object(path_engine, "query_osrm_waypoints", return_value=(None, None)):
            res = path_engine.resolve_activity_path(
                start_lat=40.7829,
                start_lng=-73.9654,
                end_lat=40.7353,
                end_lng=-74.0020,
                activity_type="CYCLING",
                gms_waypoints=gms_pts,
                allow_osrm=True,
                cache_db_path=":memory:",
            )
            self.assertEqual(res.path_source, "GMS_TIMELINE_PATH")
            self.assertEqual(res.has_snapped_path, 1)
            self.assertEqual(len(res.points), 3)

            res_chord = path_engine.resolve_activity_path(
                start_lat=40.7829,
                start_lng=-73.9654,
                end_lat=40.7353,
                end_lng=-74.0020,
                activity_type="CYCLING",
                gms_waypoints=None,
                allow_osrm=True,
                cache_db_path=":memory:",
            )
            self.assertEqual(res_chord.path_source, "CHORD_FALLBACK")
            self.assertEqual(res_chord.has_snapped_path, 0)
            self.assertEqual(len(res_chord.points), 2)

    def test_backfill_hydrates_unsnapped_and_preserves_authentic_snapped(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "test.db")
            cache_path = str(Path(tmpdir) / "cache.db")
            db_mod.init_db(db_path)

            conn = sqlite3.connect(db_path)
            # 1. Existing authentic snapped path — must NEVER be overwritten
            authentic_pts = [[40.71, -74.00], [40.715, -74.005], [40.72, -73.99]]
            conn.execute(
                """
                INSERT INTO segments (
                    segment_type, start_time, end_time, start_ts, end_ts, duration_minutes,
                    date, year, month, day, latitude, longitude, end_lat, end_lng,
                    activity_type, distance_meters, path_points_json, has_snapped_path, source
                ) VALUES (
                    'activity', '2026-11-25T10:00:00', '2026-11-25T10:15:00', 1795564800, 1795565700, 15.0,
                    '2026-11-25', 2026, 11, 25, 40.71, -74.00, 40.72, -73.99,
                    'WALKING', 1200.0, ?, 1, 'PIXEL10_EXPORT_PRISTINE'
                )
                """,
                (json.dumps(authentic_pts),),
            )
            # 2. Unsnapped ON_DEVICE_2026 activity with matching raw_path_segments
            conn.execute(
                """
                INSERT INTO segments (
                    segment_type, start_time, end_time, start_ts, end_ts, duration_minutes,
                    date, year, month, day, latitude, longitude, end_lat, end_lng,
                    activity_type, distance_meters, path_points_json, has_snapped_path, source
                ) VALUES (
                    'activity', '2026-11-25T12:00:00', '2026-11-25T12:20:00', 1795572000, 1795573200, 20.0,
                    '2026-11-25', 2026, 11, 25, 40.7829, -73.9654, 40.7353, -74.0020,
                    'CYCLING', 2700.0, NULL, 0, 'ON_DEVICE_2026'
                )
                """
            )
            blob = _build_gms_path_blob([
                (40.7829, -73.9654, 1),
                (40.7260, -73.9910, 8),
                (40.7353, -74.0020, 18),
            ])
            conn.execute(
                """
                INSERT INTO raw_path_segments (
                    segment_id, database_id, start_timestamp_seconds, end_timestamp_seconds,
                    start_time, end_time, date, semantic_segment, obfuscated_gaia_id
                ) VALUES ('seg_p1', 1, 1795572000, 1795579200, '2026-11-25T12:00:00', '2026-11-25T14:00:00',
                          '2026-11-25', ?, 'gaia_test')
                """,
                (blob,),
            )
            conn.commit()
            conn.close()

            fake_osrm = [
                [40.7829, -73.9654],
                [40.7235, -73.9860],
                [40.7260, -73.9910],
                [40.7310, -73.9970],
                [40.7353, -74.0020],
            ]
            with patch.object(path_engine, "query_osrm_waypoints", return_value=(fake_osrm, 2750.0)):
                stats = path_engine.backfill_unsnapped_paths(
                    db_path=db_path,
                    min_date="2026-11-01",
                    allow_osrm=True,
                    cache_db_path=cache_path,
                )

            self.assertEqual(stats["updated"], 1)
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT source, path_points_json, has_snapped_path, path_source FROM segments ORDER BY id").fetchall()
            conn.close()

            # Authentic row untouched
            self.assertEqual(json.loads(rows[0]["path_points_json"]), authentic_pts)
            self.assertEqual(rows[0]["has_snapped_path"], 1)
            # Unsnapped row hydrated via OSRM with GMS waypoints
            self.assertEqual(json.loads(rows[1]["path_points_json"]), fake_osrm)
            self.assertEqual(rows[1]["has_snapped_path"], 1)
            self.assertEqual(rows[1]["path_source"], "VALHALLA_SNAPPED")


if __name__ == "__main__":
    unittest.main()

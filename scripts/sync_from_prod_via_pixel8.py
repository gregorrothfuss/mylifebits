#!/usr/bin/env python3
"""
Sync Production Timeline Data via Rooted Pixel 8.

Workflow:
1. Connects to the rooted Pixel 8 (over USB or Wireless ADB).
2. Extracts GMS SQLite databases directly via root (su -c):
   - odlh-storage.db (+ WAL/SHM)
   - aux-odlh-storage.db (+ WAL/SHM)
   - portable_geller_*.db (+ WAL/SHM)
3. Automates or pulls on-device Timeline JSON export from /sdcard/Download/.
4. Preserves 100% of rolling rawSignals (71,960+ buffer) and raw paths (segment_type=3).
5. Incrementally synchronizes newly recorded days into timeline_viewer.db without
   overwriting curated or verified historical periods.
6. Emits extraction audit log with byte-for-byte and entity-level counts.
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import zoneinfo

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from breadcrumbs import decode_protobuf_fields
from enrichment.gms_enums import GMS_CODE_TO_ACTIVITY
from enrichment.place_aggregates import recompute_place_aggregates
from enrichment.place_reconciler import (
    fetch_google_maps_place_details,
    get_cached_google_place,
    record_cached_google_place,
)
from enrichment.place_types_taxonomy import map_google_types_to_category

ADB_BIN = WORKSPACE_DIR / "platform-tools" / "adb"
DEFAULT_DB = Path(os.environ.get("TIMELINE_DB_PATH") or (WORKSPACE_DIR / "timeline_viewer.db"))
EXTRACTION_DIR = WORKSPACE_DIR / "pixel8_extracted"
NYC_TZ = zoneinfo.ZoneInfo("America/New_York")

ACT_MAP: Dict[int, str] = GMS_CODE_TO_ACTIVITY



def run_adb_cmd(args: List[str], target: Optional[str] = None, timeout: int = 30) -> Tuple[int, str, str]:
    """Runs an ADB command with optional device serial/target."""
    cmd = [str(ADB_BIN)]
    if target:
        cmd.extend(["-s", target])
    cmd.extend(args)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout, res.stderr
    except Exception as e:
        return 1, "", str(e)


def resolve_device(preferred_target: Optional[str] = None) -> str:
    """Finds a connected Android device, prioritizing the rooted Pixel 8."""
    if preferred_target:
        code, out, _ = run_adb_cmd(["get-state"], target=preferred_target)
        if code == 0 and "device" in out:
            return preferred_target

    code, out, _ = run_adb_cmd(["devices", "-l"])
    lines = [l.strip() for l in out.splitlines()[1:] if l.strip()]
    devices = []
    for l in lines:
        parts = l.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append(parts[0])

    if not devices:
        raise RuntimeError("No ADB devices connected. Please connect Pixel 8 via USB or Wireless ADB.")

    # Check for root on available devices
    for d in devices:
        code, out, _ = run_adb_cmd(["shell", "su", "-c", "id"], target=d, timeout=5)
        if code == 0 and "uid=0" in out:
            return d

    # Return first available device if root check is inconclusive
    return devices[0]


def check_device_root(target: str) -> bool:
    """Verifies root access on target device."""
    code, out, _ = run_adb_cmd(["shell", "su", "-c", "id"], target=target, timeout=5)
    return code == 0 and "uid=0" in out


def extract_gms_databases(target: str, out_dir: Path) -> List[Path]:
    """Copies odlh and geller databases from /data/data/com.google.android.gms/databases/."""
    out_dir.mkdir(parents=True, exist_ok=True)
    temp_device_dir = "/sdcard/Download/timeline_db_extract_tmp"

    print(f"[*] Preparing temporary extraction directory on device: {temp_device_dir}")
    run_adb_cmd(["shell", "rm", "-rf", temp_device_dir], target=target)
    run_adb_cmd(["shell", "mkdir", "-p", temp_device_dir], target=target)

    # Copy files as root to temporary sdcard directory
    db_globs = [
        "odlh-storage.db*",
        "aux-odlh-storage.db*",
        "portable_geller*",
    ]
    for pattern in db_globs:
        copy_cmd = f"cp /data/data/com.google.android.gms/databases/{pattern} {temp_device_dir}/ 2>/dev/null || true"
        run_adb_cmd(["shell", "su", "-c", copy_cmd], target=target)

    # Copy Google Maps places cache databases
    maps_globs = [
        "gmm_myplaces.db*",
        "gmm_sync.db*",
    ]
    for pattern in maps_globs:
        copy_cmd = f"cp /data/data/com.google.android.apps.maps/databases/{pattern} {temp_device_dir}/ 2>/dev/null || true"
        run_adb_cmd(["shell", "su", "-c", copy_cmd], target=target)

    # Chmod files so adb pull can read them
    run_adb_cmd(["shell", "su", "-c", f"chmod -R 777 {temp_device_dir}"], target=target)

    # Pull files to local Mac directory
    print(f"[*] Pulling databases to {out_dir}...")
    code, out, err = run_adb_cmd(["pull", f"{temp_device_dir}/.", str(out_dir)], target=target)
    # Cleanup temporary files on device regardless of pull result
    run_adb_cmd(["shell", "rm", "-rf", temp_device_dir], target=target)
    if code != 0:
        raise RuntimeError(f"Failed to pull GMS databases from {target}: {err.strip() or out.strip()}")

    odlh_pulled = out_dir / "odlh-storage.db"
    if not odlh_pulled.exists() or odlh_pulled.stat().st_size == 0:
        raise RuntimeError(f"Extraction succeeded but {odlh_pulled} is missing or empty.")

    extracted = list(out_dir.glob("*"))
    print(f"[✓] Extracted {len(extracted)} database files to {out_dir}:")
    for f in sorted(extracted):
        print(f"    • {f.name} ({f.stat().st_size:,} bytes)")

    return extracted


def pull_latest_json_export(target: str, out_dir: Path) -> Optional[Path]:
    """Finds and pulls the newest Timeline*.json export from /sdcard/Download/."""
    out_dir.mkdir(parents=True, exist_ok=True)
    code, out, _ = run_adb_cmd(["shell", "ls", "-t", "/sdcard/Download/Timeline*.json"], target=target)
    if code != 0 or not out.strip():
        # Also check without prefix case
        code, out, _ = run_adb_cmd(["shell", "ls", "-t", "/sdcard/Download/*.json"], target=target)

    candidates = [line.strip() for line in out.splitlines() if line.strip() and not line.startswith("ls:")]
    if not candidates:
        print("[!] No Timeline JSON export found in /sdcard/Download/.")
        return None

    remote_file = candidates[0]
    local_file = out_dir / Path(remote_file).name
    print(f"[*] Pulling latest export: {remote_file} -> {local_file}")
    code, _, err = run_adb_cmd(["pull", remote_file, str(local_file)], target=target)
    if code == 0 and local_file.exists():
        print(f"[✓] Successfully pulled {local_file.name} ({local_file.stat().st_size:,} bytes)")
        return local_file
    else:
        print(f"[!] Failed to pull {remote_file}: {err.strip()}")
        return None


def parse_timestamp_and_date(ts_str: str) -> Tuple[float, str]:
    clean = ts_str.strip()
    try:
        dt = datetime.datetime.fromisoformat(clean.replace("Z", "+00:00"))
        return dt.timestamp(), clean[:10]
    except Exception:
        parts = clean[:10].split("-")
        dt = datetime.datetime(int(parts[0]), int(parts[1]), int(parts[2]), tzinfo=datetime.timezone.utc)
        return dt.timestamp(), clean[:10]


def ingest_raw_telemetry(conn: sqlite3.Connection, json_path: Path, odlh_path: Path) -> Dict[str, int]:
    """Ingests rawSignals and segment_type=3 raw paths into master database."""
    counts = {"raw_signals_buffer": 0, "raw_path_segments": 0}

    # 1. Ingest rolling rawSignals buffer
    if json_path.exists():
        print(f"[*] Ingesting rawSignals buffer from {json_path.name}...")
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        raw_signals: List[Dict] = data.get("rawSignals", [])
        source_name = json_path.name
        rows_to_insert = []

        for idx, sig in enumerate(raw_signals):
            signal_type = "unknown"
            ts_str = ""
            if "position" in sig:
                signal_type = "position"
                ts_str = sig["position"].get("timestamp", "")
            elif "wifiScan" in sig:
                signal_type = "wifiScan"
                ts_str = sig["wifiScan"].get("deliveryTime", "")
            elif "activityRecord" in sig:
                signal_type = "activityRecord"
                ts_str = sig["activityRecord"].get("timestamp", "")

            if not ts_str:
                continue

            u_ts, date_str = parse_timestamp_and_date(ts_str)
            canonical_json = json.dumps(sig, sort_keys=True, separators=(",", ":"))
            payload_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
            rows_to_insert.append((
                source_name,
                idx,
                signal_type,
                ts_str,
                u_ts,
                date_str,
                payload_hash,
                canonical_json,
            ))

        conn.executemany("""
        INSERT INTO raw_signals_buffer (
            source_export, export_index, signal_type, timestamp, ts, date, payload_hash, payload_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_export, export_index) DO NOTHING;
        """, rows_to_insert)
        conn.commit()

        cur = conn.execute("SELECT COUNT(*) FROM raw_signals_buffer;")
        counts["raw_signals_buffer"] = cur.fetchone()[0]
        print(f"[✓] raw_signals_buffer now contains {counts['raw_signals_buffer']:,} records.")

    # 2. Ingest raw GPS paths (segment_type=3)
    if odlh_path.exists():
        print(f"[*] Ingesting raw path segments (segment_type=3) from {odlh_path.name}...")
        odlh_conn = sqlite3.connect(odlh_path)
        odlh_cur = odlh_conn.cursor()
        odlh_cur.execute("""
        SELECT _id, database_id, origin_id, segment_id, semantic_segment, obfuscated_gaia_id,
               shown_in_timeline, is_finalized, start_timestamp_seconds, end_timestamp_seconds,
               segment_type, hierarchy_level, fprint
        FROM semantic_segment_table
        WHERE segment_type = 3;
        """)
        rows = odlh_cur.fetchall()
        path_rows = []
        for r in rows:
            (
                _id, db_id, orig_id, seg_id, blob, gaia,
                shown, finalized, start_sec, end_sec,
                seg_type, hier, fprint
            ) = r
            dt_start = datetime.datetime.fromtimestamp(start_sec, tz=datetime.timezone.utc)
            dt_end = datetime.datetime.fromtimestamp(end_sec, tz=datetime.timezone.utc)
            path_rows.append((
                seg_id, db_id, orig_id, start_sec, end_sec,
                dt_start.isoformat(), dt_end.isoformat(),
                dt_start.strftime("%Y-%m-%d"), blob, gaia,
                shown, finalized, hier, fprint
            ))

        conn.executemany("""
        INSERT INTO raw_path_segments (
            segment_id, database_id, origin_id, start_timestamp_seconds, end_timestamp_seconds,
            start_time, end_time, date, semantic_segment, obfuscated_gaia_id,
            shown_in_timeline, is_finalized, hierarchy_level, fprint
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(segment_id) DO NOTHING;
        """, path_rows)
        conn.commit()
        odlh_conn.close()

        cur = conn.execute("SELECT COUNT(*) FROM raw_path_segments;")
        counts["raw_path_segments"] = cur.fetchone()[0]
        print(f"[✓] raw_path_segments now contains {counts['raw_path_segments']:,} records.")

    # 2.5 Ingest authentic Google Maps saved/cached places
    myplaces_path = odlh_path.parent / "gmm_myplaces.db"
    if myplaces_path.exists():
        ingest_gmm_places(conn, myplaces_path)

    # 3. Ingest semantic visits & activities (segment_type=1, 2)
    if odlh_path.exists():
        new_segs_count = ingest_semantic_segments(conn, odlh_path)
        recompute_place_aggregates(conn)
        conn.commit()
        cur = conn.execute("SELECT COUNT(*) FROM segments;")
        counts["segments"] = cur.fetchone()[0]
        counts["new_semantic_segments"] = new_segs_count

    return counts


def place_id_from_ftid(cell_hex: str, fp_hex: str) -> str:
    cell_id = int(cell_hex, 16)
    fprint = int(fp_hex, 16)
    raw = bytearray([0x0A, 0x12, 0x09])
    raw.extend(struct.pack("<Q", cell_id))
    raw.append(0x11)
    raw.extend(struct.pack("<Q", fprint))
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def ingest_gmm_places(conn: sqlite3.Connection, myplaces_path: Path) -> int:
    """Ingests authentic Google Maps saved and cached places directly into places table."""
    if not myplaces_path.exists():
        return 0
    import urllib.parse
    gmm_conn = sqlite3.connect(myplaces_path)
    cur = gmm_conn.cursor()
    rows = cur.execute("SELECT sync_item, latitude, longitude FROM sync_item;").fetchall()
    gmm_conn.close()

    m_cur = conn.cursor()
    count = 0
    for blob, lat_e6, lng_e6 in rows:
        ftids = re.findall(rb"0x([0-9a-f]{16}):0x([0-9a-f]{16})", blob)
        if not ftids:
            continue
        c_hex, fp_hex = ftids[0][0].decode(), ftids[0][1].decode()
        pid = place_id_from_ftid(c_hex, fp_hex)

        m_url = re.search(rb"https?://maps\.google\.com/\?q=([^&]+)&ftid=", blob)
        if not m_url:
            continue
        q = urllib.parse.unquote(m_url.group(1).decode("utf-8", errors="ignore")).replace("+", " ")
        parts = [p.strip() for p in q.split(",") if p.strip()]
        # Avoid storing truncated street-number prefixes as venue names when ?q= is a raw address
        raw_first = parts[0] if parts else "Location"
        if re.match(r"^\d+\s+", raw_first) and len(parts) >= 2:
            name = q
        else:
            name = raw_first
        addr = q
        lat = lat_e6 / 1e6 if lat_e6 else None
        lng = lng_e6 / 1e6 if lng_e6 else None

        city = None
        if len(parts) >= 2:
            for p in parts[1:]:
                if any(c in p for c in ["Brooklyn", "Queens", "Manhattan", "Bronx", "Staten Island", "New York", "Philadelphia", "Cambridge", "Boston", "Zurich", "Zürich", "Bangkok"]):
                    city = p.strip()
                    break

        if pid and pid.startswith("ChIJg0cFWRJZwokR") and name and ("Citi Bike:" in name or "Bay Wheels:" in name):
            continue

        m_cur.execute("""
        INSERT INTO places (place_id, name, address, latitude, longitude, source, category, city)
        VALUES (?, ?, ?, ?, ?, 'GMM_CACHE', 'Other / POI', ?)
        ON CONFLICT(place_id) DO UPDATE SET
            name = CASE WHEN places.name IS NULL OR places.name = 'Location' THEN excluded.name ELSE places.name END,
            address = COALESCE(places.address, excluded.address),
            latitude = COALESCE(places.latitude, excluded.latitude),
            longitude = COALESCE(places.longitude, excluded.longitude),
            city = COALESCE(places.city, excluded.city);
        """, (pid, name, addr, lat, lng, city))
        count += 1

    conn.commit()
    print(f"[✓] Synchronized {count:,} authentic places from {myplaces_path.name}.")
    return count


def _decode_signed_tz_minutes(top: Dict[int, Any], field_num: int) -> Optional[datetime.timezone]:
    """Decode signed 64-bit varint UTC offset minutes from ODLH protobuf top[7]/top[8]."""
    if field_num not in top:
        return None
    raw = top[field_num][0][1]
    if not isinstance(raw, int):
        return None
    if raw >= (1 << 63):
        raw -= (1 << 64)
    if -720 <= raw <= 840:
        return datetime.timezone(datetime.timedelta(minutes=raw))
    return None


def ingest_semantic_segments(conn: sqlite3.Connection, odlh_path: Path, since_ts: Optional[float] = None) -> int:
    """Ingests newly recorded visits and activities from odlh-storage.db into segments atomically."""
    if not odlh_path.exists():
        return 0

    cur = conn.cursor()
    if since_ts is None:
        # Anchor watermark to historical baseline TAKEOUT_2024 only so PIXEL10_EXPORT_2026,
        # USER_EDIT, USER_MANUAL, citibike, or recovered visits never freeze earlier ON_DEVICE_2026 days.
        max_ts_res = cur.execute(
            """
            SELECT MAX(end_ts) FROM segments
            WHERE source = 'TAKEOUT_2024';
            """
        ).fetchone()
        since_ts = float(max_ts_res[0]) if max_ts_res and max_ts_res[0] else 0.0

    print(f"[*] Ingesting semantic visits & activities from {odlh_path.name} (since end_ts >= {since_ts})...")

    odlh_conn = sqlite3.connect(odlh_path)
    odlh_cur = odlh_conn.cursor()

    # Use end_timestamp_seconds >= since_ts so overnight visits straddling since_ts are preserved
    odlh_cur.execute("""
    SELECT segment_id, segment_type, COALESCE(hierarchy_level, 0), start_timestamp_seconds, end_timestamp_seconds, semantic_segment
    FROM semantic_segment_table
    WHERE segment_type IN (1, 2) AND end_timestamp_seconds >= ?
    ORDER BY start_timestamp_seconds ASC;
    """, (since_ts,))
    rows = odlh_cur.fetchall()

    def decode_point(pt_bytes: bytes) -> Tuple[Optional[float], Optional[float]]:
        f = decode_protobuf_fields(pt_bytes)
        lat = struct.unpack("<i", f[1][0][1])[0] / 1e7 if 1 in f else None
        lng = struct.unpack("<i", f[2][0][1])[0] / 1e7 if 2 in f else None
        return lat, lng

    SEMANTIC_TYPE_MAP = {1: "HOME", 2: "WORK", 3: "INFERRED_HOME", 4: "INFERRED_WORK", 5: "SEARCHED_ADDRESS"}

    parsed_records: List[Dict[str, Any]] = []
    for seg_id, seg_type, hier_level, start_sec, end_sec, blob in rows:
        top = decode_protobuf_fields(blob)
        tz_start = _decode_signed_tz_minutes(top, 7) or NYC_TZ
        tz_end = _decode_signed_tz_minutes(top, 8) or tz_start
        dt_start = datetime.datetime.fromtimestamp(start_sec, tz=tz_start)
        dt_end = datetime.datetime.fromtimestamp(end_sec, tz=tz_end)
        duration_min = round((end_sec - start_sec) / 60.0, 2)
        payload_bytes = top[3][0][1] if 3 in top else b""
        payload = decode_protobuf_fields(payload_bytes) if payload_bytes else {}

        if seg_type == 1:  # Visit
            v_details = decode_protobuf_fields(payload[1][0][1]) if 1 in payload else {}
            v_prob = (
                struct.unpack("<f", v_details[2][0][1])[0]
                if 2 in v_details and isinstance(v_details[2][0][1], bytes) and len(v_details[2][0][1]) == 4
                else 1.0
            )
            cand = decode_protobuf_fields(v_details[4][0][1]) if 4 in v_details else {}
            c_prob = (
                struct.unpack("<f", cand[3][0][1])[0]
                if 3 in cand and isinstance(cand[3][0][1], bytes) and len(cand[3][0][1]) == 4
                else 0.0
            )
            sem_code = cand[2][0][1] if 2 in cand and isinstance(cand[2][0][1], int) else 0
            sem_type_str = SEMANTIC_TYPE_MAP.get(sem_code, "visit")

            lat, lng = (None, None)
            if 5 in cand:
                lat, lng = decode_point(cand[5][0][1])
            pid = None
            if 1 in cand:
                fid_fields = decode_protobuf_fields(cand[1][0][1])
                if 1 in fid_fields and 2 in fid_fields:
                    fp = struct.unpack("<Q", fid_fields[1][0][1])[0]
                    cid = struct.unpack("<Q", fid_fields[2][0][1])[0]
                    b = struct.pack("<BBBQBQ", 0x0A, 0x12, 0x09, cid, 0x11, fp)
                    pid = base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")

            pname, paddr, pcat, pcity, psource, pprim = (None, None, "Other / POI", "New York", None, None)
            if pid:
                p_row = cur.execute(
                    "SELECT name, address, category, city, source, primary_type FROM places WHERE place_id = ?",
                    (pid,),
                ).fetchone()
                if p_row:
                    pname, paddr, pcat, pcity, psource, pprim = p_row
                is_address_only = bool(
                    pname
                    and psource in ("DEVICE_BACKUP_GMM_SYNC", "GMM_CACHE", None)
                    and re.match(r"^\d+\s+.+,", pname)
                )
                if (not pname or pname == "Location" or is_address_only) and pid.startswith("ChIJ"):
                    # First check authoritative poi_reviews for a real venue name on this exact place_id
                    rev_row = cur.execute(
                        """
                        SELECT place_name FROM poi_reviews
                        WHERE matched_place_id = ?
                          AND place_name IS NOT NULL AND TRIM(place_name) != ''
                          AND LOWER(place_name) NOT IN ('unknown place', 'by visitors')
                          AND place_name NOT LIKE 'Place ChIJ%'
                        ORDER BY id DESC LIMIT 1;
                        """,
                        (pid,),
                    ).fetchone()
                    if rev_row and rev_row[0]:
                        pname = rev_row[0].strip()
                        cur.execute("UPDATE places SET name = ? WHERE place_id = ?;", (pname, pid))
                        is_address_only = False

                if (not pname or pname == "Location" or is_address_only) and pid.startswith("ChIJ"):
                    resolved = None
                    is_cached, cached = get_cached_google_place(conn, pid)
                    if is_cached:
                        resolved = cached
                    elif not is_address_only:
                        resolved = fetch_google_maps_place_details(pid, conn=conn)
                    else:
                        # Address-only placeholder already exists in `places`, so bypass catalog short-circuit once
                        import html as _html
                        import urllib.request as _urlreq

                        try:
                            _url = f"https://www.google.com/maps/place/?q=place_id:{pid}"
                            _hdrs = {
                                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                                "Accept-Language": "en-US,en;q=0.9",
                            }
                            _page = _urlreq.urlopen(_urlreq.Request(_url, headers=_hdrs), timeout=10).read().decode("utf-8", errors="ignore")
                            _m = re.search(r'(/maps/preview/place\?[^\"]+)', _page)
                            if _m:
                                _prev = _html.unescape(_m.group(1).replace(r"\u0026", "&").replace(r"\x26", "&"))
                                _raw = _urlreq.urlopen(_urlreq.Request("https://www.google.com" + _prev, headers=_hdrs), timeout=10).read().decode("utf-8", errors="ignore")
                                _data = json.loads(_raw[_raw.find("["):])
                                _name = _data[6][11] if len(_data) > 6 and _data[6] and len(_data[6]) > 11 else None
                                _addr = _data[6][18] if len(_data) > 6 and _data[6] and len(_data[6]) > 18 else None
                                _types = _data[6][13] if len(_data) > 6 and _data[6] and len(_data[6]) > 13 and isinstance(_data[6][13], list) else []
                                _pt = _types[0].lower().replace(" ", "_") if _types else None
                                if _name:
                                    resolved = {
                                        "place_id": pid,
                                        "name": _name,
                                        "address": _addr,
                                        "category": map_google_types_to_category(_pt, [t.lower().replace(" ", "_") for t in _types]) or "Other / POI",
                                        "primary_type": _pt,
                                        "types": _types,
                                        "latitude": lat,
                                        "longitude": lng,
                                    }
                            record_cached_google_place(conn, pid, resolved, status="RESOLVED" if resolved else "NOT_FOUND")
                        except Exception:
                            # Never poison google_place_cache with permanent NOT_FOUND on transient network errors
                            resolved = None
                    if resolved and resolved.get("name"):
                        pname = resolved["name"]
                        paddr = resolved.get("address") or paddr
                        if paddr and paddr.startswith(f"{pname}, "):
                            paddr = paddr[len(pname) + 2:]
                        pcat = resolved.get("category") or pcat or "Other / POI"
                        pcity = resolved.get("city") or pcity or "New York"
                        cur.execute(
                            """
                            INSERT INTO places (place_id, name, address, latitude, longitude, source, category, city, primary_type)
                            VALUES (?, ?, ?, ?, ?, 'google_place_cache', ?, ?, ?)
                            ON CONFLICT(place_id) DO UPDATE SET
                                name = excluded.name,
                                address = COALESCE(excluded.address, places.address),
                                latitude = COALESCE(places.latitude, excluded.latitude),
                                longitude = COALESCE(places.longitude, excluded.longitude),
                                category = COALESCE(excluded.category, places.category),
                                city = COALESCE(places.city, excluded.city),
                                primary_type = COALESCE(excluded.primary_type, places.primary_type);
                            """,
                            (
                                pid,
                                pname,
                                paddr,
                                resolved.get("latitude") or lat,
                                resolved.get("longitude") or lng,
                                pcat,
                                pcity,
                                resolved.get("primary_type"),
                            ),
                        )

            # Geographic refinement for city (avoid mislabeling Lower/Midtown Manhattan as Brooklyn)
            if lat is not None and lng is not None:
                if 39.8 <= lat <= 40.1 and -75.3 <= lng <= -75.0:
                    pcity = "Philadelphia"
                elif 41.4 <= lat <= 41.6 and -74.1 <= lng <= -73.8:
                    pcity = "Beacon"

            effective_prob = round(c_prob if c_prob > 0.0 else v_prob, 2)
            is_unconfirmed_flag = 1 if (not pid or pname in (None, "Location") or (0.0 < c_prob < 0.50)) else 0
            pname = pname or "Location"
            parsed_records.append({
                "segment_type": "visit",
                "start_time": dt_start.isoformat(),
                "end_time": dt_end.isoformat(),
                "start_ts": float(start_sec),
                "end_ts": float(end_sec),
                "duration_minutes": duration_min,
                "date": dt_start.strftime("%Y-%m-%d"),
                "year": dt_start.year,
                "month": dt_start.month,
                "day": dt_start.day,
                "latitude": lat,
                "longitude": lng,
                "end_lat": None,
                "end_lng": None,
                "place_id": pid,
                "place_name": pname,
                "place_address": paddr,
                "semantic_type": sem_type_str,
                "activity_type": None,
                "distance_meters": 0.0,
                "probability": effective_prob,
                "source": "ON_DEVICE_2026",
                "category": pcat,
                "city": pcity,
                "source_key": seg_id,
                "path_points_json": None,
                "has_snapped_path": 0,
                "is_unconfirmed": is_unconfirmed_flag,
                "hierarchy_level": hier_level,
            })
        elif seg_type == 2:  # Activity
            a_details = decode_protobuf_fields(payload[2][0][1]) if 2 in payload else {}
            s_lat, s_lng = decode_point(a_details[1][0][1]) if 1 in a_details else (None, None)
            e_lat, e_lng = decode_point(a_details[2][0][1]) if 2 in a_details else (None, None)
            dist_m = struct.unpack("<f", a_details[3][0][1])[0] if 3 in a_details else 0.0
            act_enum = 2
            prob = 1.0
            if 6 in a_details:
                t6_fields = decode_protobuf_fields(a_details[6][0][1])
                act_enum = t6_fields[1][0][1] if 1 in t6_fields else 2
                prob = struct.unpack("<f", t6_fields[2][0][1])[0] if 2 in t6_fields else 1.0
            act_name = ACT_MAP.get(act_enum, "WALKING")
            # Invariant 4: Multi-Factor Physical Validation for Travel Modes
            if act_name == "FLYING" and dist_m < 300000:
                act_name = "IN_PASSENGER_VEHICLE"

            city = None
            ref_lat = s_lat or e_lat
            ref_lng = s_lng or e_lng
            if ref_lat is not None and ref_lng is not None:
                if 39.8 <= ref_lat <= 40.1 and -75.3 <= ref_lng <= -75.0:
                    city = "Philadelphia"
                elif 41.4 <= ref_lat <= 41.6 and -74.1 <= ref_lng <= -73.8:
                    city = "Beacon"
                elif 40.48 <= ref_lat <= 40.92 and -74.26 <= ref_lng <= -73.70:
                    city = "New York"

            parsed_records.append({
                "segment_type": "activity",
                "start_time": dt_start.isoformat(),
                "end_time": dt_end.isoformat(),
                "start_ts": float(start_sec),
                "end_ts": float(end_sec),
                "duration_minutes": duration_min,
                "date": dt_start.strftime("%Y-%m-%d"),
                "year": dt_start.year,
                "month": dt_start.month,
                "day": dt_start.day,
                "latitude": s_lat,
                "longitude": s_lng,
                "end_lat": e_lat,
                "end_lng": e_lng,
                "place_id": None,
                "place_name": None,
                "place_address": None,
                "semantic_type": "activity",
                "activity_type": act_name,
                "distance_meters": round(dist_m, 1),
                "probability": round(prob, 2),
                "source": "ON_DEVICE_2026",
                "category": None,
                "city": city,
                "source_key": seg_id,
                "path_points_json": None,
                "has_snapped_path": 0,
                "is_unconfirmed": 0,
                "hierarchy_level": 0,
            })

    # Propagate departure/arrival coordinates from immediately adjacent segments (<= 15 min gap)
    for i, rec in enumerate(parsed_records):
        if rec["segment_type"] == "activity":
            if rec["latitude"] is None and i > 0:
                prev = parsed_records[i - 1]
                if abs(rec["start_ts"] - prev["end_ts"]) <= 900:
                    p_lat = prev["end_lat"] if prev["segment_type"] == "activity" and prev["end_lat"] is not None else prev["latitude"]
                    p_lng = prev["end_lng"] if prev["segment_type"] == "activity" and prev["end_lng"] is not None else prev["longitude"]
                    if p_lat is not None:
                        rec["latitude"] = p_lat
                        rec["longitude"] = p_lng
            if rec["end_lat"] is None and i + 1 < len(parsed_records):
                nxt = parsed_records[i + 1]
                if abs(nxt["start_ts"] - rec["end_ts"]) <= 900 and nxt["latitude"] is not None:
                    rec["end_lat"] = nxt["latitude"]
                    rec["end_lng"] = nxt["longitude"]

    # Preserve existing snapped paths for matching source_keys before atomic replace
    existing_paths_by_key: dict[str, tuple[Optional[str], int, Optional[str]]] = {}
    for sk, pj, hsp, psrc in cur.execute(
        """
        SELECT source_key, path_points_json, has_snapped_path, path_source
        FROM segments
        WHERE source = 'ON_DEVICE_2026'
          AND source_key IS NOT NULL
          AND path_points_json IS NOT NULL
          AND end_ts >= ?;
        """,
        (since_ts,),
    ).fetchall():
        existing_paths_by_key[str(sk)] = (pj, int(hsp or 0), psrc)

    for r in parsed_records:
        if r["segment_type"] == "activity" and r.get("source_key") in existing_paths_by_key:
            pj, hsp, psrc = existing_paths_by_key[r["source_key"]]
            r["path_points_json"] = pj
            r["has_snapped_path"] = hsp
            r["path_source"] = psrc

    rows_to_insert = [
        (
            r["segment_type"], r["start_time"], r["end_time"], r["start_ts"], r["end_ts"], r["duration_minutes"],
            r["date"], r["year"], r["month"], r["day"], r["latitude"], r["longitude"], r["end_lat"], r["end_lng"],
            r["place_id"], r["place_name"], r["place_address"], r["semantic_type"], r["activity_type"],
            r["distance_meters"], r["probability"], r["hierarchy_level"], r["source"], r["category"], r["city"], r["source_key"],
            r["path_points_json"], r["has_snapped_path"], r["is_unconfirmed"], r.get("path_source")
        )
        for r in parsed_records
    ]

    # Atomic replace ONLY after all rows are parsed successfully, with global + per-day non-regression guards
    prev_count = cur.execute(
        "SELECT COUNT(*) FROM segments WHERE source = 'ON_DEVICE_2026' AND end_ts >= ?;",
        (since_ts,),
    ).fetchone()[0]
    if prev_count >= 50 and len(rows_to_insert) < int(prev_count * 0.85):
        odlh_conn.close()
        raise RuntimeError(
            f"Refusing destructive sync: parsed {len(rows_to_insert)} segments vs {prev_count} existing "
            f"since {since_ts} (>15% drop). Aborting before DELETE."
        )

    # Per-day non-regression & Fresh GeoJSON Supremacy guard:
    # Never overwrite a date already backed by PIXEL10_EXPORT_2026, or where odlh-storage.db has fewer visits OR fewer activities.
    existing_visits_by_date: dict[str, int] = {}
    existing_acts_by_date: dict[str, int] = {}
    for d_row, stype_row, cnt_row in cur.execute(
        """
        SELECT date, segment_type, COUNT(*) FROM segments
        WHERE source IN ('ON_DEVICE_2026', 'PIXEL10_EXPORT_2026')
          AND end_ts >= ?
        GROUP BY date, segment_type;
        """,
        (since_ts,),
    ).fetchall():
        if stype_row == "visit":
            existing_visits_by_date[str(d_row)] = int(cnt_row)
        elif stype_row == "activity":
            existing_acts_by_date[str(d_row)] = int(cnt_row)

    geojson_protected_dates = {
        str(r[0])
        for r in cur.execute(
            "SELECT DISTINCT date FROM segments WHERE source = 'PIXEL10_EXPORT_2026' AND end_ts >= ?;",
            (since_ts,),
        ).fetchall()
    }

    incoming_visits_by_date: dict[str, int] = {}
    incoming_acts_by_date: dict[str, int] = {}
    for r in parsed_records:
        d = str(r["date"])
        if r["segment_type"] == "visit":
            incoming_visits_by_date[d] = incoming_visits_by_date.get(d, 0) + 1
        elif r["segment_type"] == "activity":
            incoming_acts_by_date[d] = incoming_acts_by_date.get(d, 0) + 1

    protected_dates = set(geojson_protected_dates)
    for d, prev_v in existing_visits_by_date.items():
        if incoming_visits_by_date.get(d, 0) < prev_v:
            protected_dates.add(d)
    for d, prev_a in existing_acts_by_date.items():
        if incoming_acts_by_date.get(d, 0) < prev_a:
            protected_dates.add(d)

    if protected_dates:
        print(
            f"[*] Per-day non-regression guard: preserving {len(protected_dates)} protected/higher-fidelity day(s) "
            f"(sample: {sorted(protected_dates)[-5:]})"
        )
        rows_to_insert = [row for row in rows_to_insert if str(row[6]) not in protected_dates]

    if rows_to_insert:
        if protected_dates:
            placeholders = ",".join("?" for _ in protected_dates)
            cur.execute(
                f"DELETE FROM segments WHERE source = 'ON_DEVICE_2026' AND end_ts >= ? AND date NOT IN ({placeholders});",
                (since_ts, *sorted(protected_dates)),
            )
        else:
            cur.execute("DELETE FROM segments WHERE source = 'ON_DEVICE_2026' AND end_ts >= ?;", (since_ts,))
        cur.executemany("""
        INSERT INTO segments (
            segment_type, start_time, end_time, start_ts, end_ts, duration_minutes,
            date, year, month, day, latitude, longitude, end_lat, end_lng,
            place_id, place_name, place_address, semantic_type, activity_type,
            distance_meters, probability, hierarchy_level, source, category, city, source_key,
            path_points_json, has_snapped_path, is_unconfirmed, path_source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, rows_to_insert)
        conn.commit()

    odlh_conn.close()
    print(f"[✓] Successfully inserted {len(rows_to_insert)} newly recorded semantic segments into master timeline_viewer.db.")
    return len(rows_to_insert)


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract and synchronize Timeline data via rooted Pixel 8.")
    parser.add_argument("--device", help="ADB target device serial or IP:port")
    parser.add_argument("--skip-extract", action="store_true", help="Skip ADB extraction and use existing files in pixel8_extracted/")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="Path to master timeline_viewer.db")
    args = parser.parse_args()

    print("=================================================================")
    print("      PRODUCTION TIMELINE SYNC VIA ROOTED PIXEL 8 GATEWAY        ")
    print("=================================================================")

    target_dir = EXTRACTION_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    if not args.skip_extract:
        target = resolve_device(args.device)
        print(f"[*] Target Device: {target}")

        if not check_device_root(target):
            raise PermissionError(f"Device {target} does not grant root (su) access. Ensure SuperSU/Magisk is enabled.")
        print("[✓] Root access confirmed.")

        extract_gms_databases(target, target_dir)
        pull_latest_json_export(target, target_dir)
    else:
        print(f"[*] Skipping live extraction, reading from {target_dir}...")

    # Locate pulled artifacts (dynamically prefer newest dated Pixel 10 export over stale Timeline-latest.json)
    odlh_file = target_dir / "odlh-storage.db"
    json_candidates = sorted(list(target_dir.glob("*.json")), key=lambda p: p.stat().st_mtime, reverse=True)
    p10_candidates = sorted(
        [p for p in (WORKSPACE_DIR / "pixel10_export").glob("Timeline-*.json") if p.name != "Timeline-latest.json"],
        key=lambda p: p.name,
        reverse=True,
    )
    fallback_json = p10_candidates[0] if p10_candidates else (WORKSPACE_DIR / "pixel10_export" / "Timeline-latest.json")
    json_file = json_candidates[0] if json_candidates else fallback_json

    # Connect to master database via canonical get_db_connection (WAL, foreign_keys, recursive_triggers, busy_timeout)
    from db import get_db_connection
    conn = get_db_connection(args.db)
    counts = ingest_raw_telemetry(conn, json_file, odlh_file)
    conn.close()

    # Hydrate any newly imported unsnapped activities from raw_path_segments + OSRM
    try:
        from path_engine import backfill_unsnapped_paths

        path_stats = backfill_unsnapped_paths(db_path=args.db, min_date="2026-07-01", allow_osrm=True, throttle_s=0.05)
        print(
            f"[✓] Path hydration: updated={path_stats['updated']} "
            f"(osrm={path_stats['osrm_snapped']}, gms={path_stats['gms_timeline_path']}, "
            f"flight={path_stats['great_circle']}, chord={path_stats['chord_fallback']})"
        )
    except Exception as exc:
        print(f"[!] Warning: post-sync path hydration failed: {exc}")

    print("=================================================================")
    print("                PRODUCTION SYNC SUMMARY REPORT                  ")
    print(f"  • Extracted SQLite DBs: {len(list(target_dir.glob('*.db*')))} files")
    print(f"  • JSON Export File:     {json_file.name}")
    print(f"  • Master rawSignals:    {counts['raw_signals_buffer']:,}")
    print(f"  • Master Raw Paths:     {counts['raw_path_segments']:,}")
    print(f"  • New Semantic Segments:{counts.get('new_semantic_segments', 0):,}")
    print(f"  • Total Master Segments:{counts.get('segments', 0):,}")
    print("=================================================================")


if __name__ == "__main__":
    main()

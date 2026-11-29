#!/usr/bin/env python3
"""
scripts/sync_citibike.py

Canonical, API-based Citi Bike & Bay Wheels Ride Exporter and Timeline Reconciler.

Replaces the archived, error-prone ADB OCR scrapers with direct, millisecond-precision
Lyft Last-Mile Ride History API ingestion (`https://api.lyft.com/v1/last-mile/ride-history`),
authenticated via the rooted Pixel 8a's Citi Bike OAuth token (auto-refreshed if expired).

Guarantees:
1. Zero OCR: 100% authentic station UUIDs, station names, distances, timezones, and ms timestamps.
2. Multi-network GBFS resolution: Resolves stations against both live NYC Citi Bike GBFS and
   live Bay Wheels (SF/Berkeley) GBFS, plus historical retired stations (excluding fallback coords).
3. Fail-Loudly (Zero Silent Fallbacks): Never assigns hardcoded fallback coordinates
   or synthetic ChIJg0cFWRJZwokR... dock IDs. Unresolvable stations are logged and skipped.
4. Canonical Schema & Invariants:
   - Flanks every cycling leg with 15-second origin/destination dock visits in local timezone.
   - Uses uppercase `activity_type = 'CYCLING'` and normalized `category = 'Travel & Transit'`.
   - Enforces non-overlapping monotonic boundaries with existing visits and activities.
   - Snaps cycling legs via `path_engine.resolve_activity_path` (Valhalla/OSRM).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import re
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

WORKSPACE = Path(__file__).resolve().parent.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

import path_engine
from enrichment.local_timezone import get_timezone_name

ADB_BIN = WORKSPACE / "platform-tools" / "adb"
TIMELINE_DB = WORKSPACE / "timeline_viewer.db"
RIDES_DB = WORKSPACE / "scratch" / "citibike_rides.db"
SNAPPED_CACHE_DB = WORKSPACE / "snapped_routes_cache.db"

GBFS_FEEDS = [
    ("citibike", "Citi Bike", "https://gbfs.citibikenyc.com/gbfs/en/station_information.json", WORKSPACE / "scratch" / "citibike_gbfs_stations.json"),
    ("baywheels", "Bay Wheels", "https://gbfs.baywheels.com/gbfs/en/station_information.json", WORKSPACE / "scratch" / "baywheels_gbfs_stations.json"),
]
HISTORICAL_CATALOG_PATH = WORKSPACE / "scratch" / "citibike_full_stations_catalog.json"

LYFT_API_URL = "https://api.lyft.com/v1/last-mile/ride-history"
CITIBIKE_PKG = "com.citibikenyc.citibike"
TOKEN_PREFS_PATH = f"/data/data/{CITIBIKE_PKG}/shared_prefs/lyft_access_token_preferences.xml"

# Optional banned fallback coordinate from environment ("lat,lng") + banned legacy synthetic prefix.
import os as _os
_banned_env = _os.environ.get("CITIBIKE_BANNED_COORD", "").strip()
if _banned_env and "," in _banned_env:
    _blat, _blng = (float(x.strip()) for x in _banned_env.split(",", 1))
    BANNED_FALLBACK_LAT: Optional[float] = _blat
    BANNED_FALLBACK_LNG: Optional[float] = _blng
else:
    BANNED_FALLBACK_LAT = None
    BANNED_FALLBACK_LNG = None
BANNED_SYNTHETIC_PREFIX = "ChIJg0cFWRJZwokR"


def is_banned_fallback_coord(lat: Optional[float], lng: Optional[float]) -> bool:
    if lat is None or lng is None:
        return True
    try:
        la, lo = float(lat), float(lng)
    except (TypeError, ValueError):
        return True
    if abs(la) < 0.01 and abs(lo) < 0.01:
        return True
    if BANNED_FALLBACK_LAT is not None and BANNED_FALLBACK_LNG is not None:
        return abs(la - BANNED_FALLBACK_LAT) < 0.00015 and abs(lo - BANNED_FALLBACK_LNG) < 0.00015
    return False


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return r * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def normalize_station_name(name: str) -> str:
    if not name:
        return ""
    n = re.sub(r"^(?:citi\s*bike|bay\s*wheels)\s*:\s*", "", name.strip(), flags=re.IGNORECASE)
    n = re.sub(r"[©•_\*~]", " ", n)
    n = re.sub(r"([a-z])([A-Z])", r"\1 \2", n)
    n = re.sub(r"([a-zA-Z])(\d)", r"\1 \2", n)
    n = re.sub(r"(\d)([a-zA-Z])", r"\1 \2", n)
    n = re.sub(r"\bave([a-z])\b", r"ave \1", n, flags=re.IGNORECASE)
    n = n.lower()
    n = re.sub(r"\b(street|st\.?)\b", "st", n)
    n = re.sub(r"\b(avenue|ave\.?)\b", "ave", n)
    n = re.sub(r"\b(place|pl\.?)\b", "pl", n)
    n = re.sub(r"\b(boulevard|blvd\.?)\b", "blvd", n)
    n = re.sub(r"\b(road|rd\.?)\b", "rd", n)
    n = re.sub(r"\b(court|ct\.?)\b", "ct", n)
    n = re.sub(r"\b(drive|dr\.?)\b", "dr", n)
    n = re.sub(r"\b1st\b", "1", n)
    n = re.sub(r"\b2nd\b", "2", n)
    n = re.sub(r"\b3rd\b", "3", n)
    n = re.sub(r"\b(\d+)th\b", r"\1", n)
    n = re.sub(r"\bbart\s+station\b", "bart", n)

    for delim in (" & ", " and ", " at "):
        if delim in n:
            p1, p2 = n.split(delim, 1)
            s1 = " ".join(re.sub(r"[^a-z0-9]", " ", p1).split())
            s2 = " ".join(re.sub(r"[^a-z0-9]", " ", p2).split())
            a, b = sorted([s1, s2])
            return f"{a} & {b}"

    return " ".join(re.sub(r"[^a-z0-9]", " ", n).split())


def decode_place_id(pid: str) -> Optional[Tuple[int, int]]:
    if not pid or not pid.startswith("ChIJ"):
        return None
    try:
        raw = pid[4:] + "=="
        b = base64.b64decode(raw, altchars="-_")
        if len(b) >= 17 and b[8] == 0x11:
            cid = struct.unpack("<Q", b[:8])[0]
            fp = struct.unpack("<Q", b[9:17])[0]
            return cid, fp
    except Exception:
        pass
    return None


def mint_canonical_place_id(lat: float, lng: float, key: str, spatial_cells: Sequence[Tuple[float, float, int]]) -> str:
    """Mint a deterministic ChIJ Place ID anchored to the nearest authentic S2 cell."""
    best_dist = float("inf")
    best_cid = 0x89C25982532B9C53
    for glat, glng, gcid in spatial_cells:
        d = (lat - glat) ** 2 + (lng - glng) ** 2
        if d < best_dist:
            best_dist = d
            best_cid = gcid
    digest = hashlib.sha256(f"bikeshare:{key}:{lat:.5f}:{lng:.5f}".encode("utf-8")).digest()
    fprint = struct.unpack("<Q", digest[:8])[0]
    raw = struct.pack("<Q", best_cid & 0xFFFFFFFFFFFFFFFF) + b"\x11" + struct.pack("<Q", fprint & 0xFFFFFFFFFFFFFFFF)
    return "ChIJ" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def find_adb_device(explicit_device: Optional[str] = None) -> str:
    if explicit_device:
        return explicit_device
    adb = str(ADB_BIN) if ADB_BIN.exists() else "adb"
    res = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=10, check=True)
    devices: List[Tuple[str, str]] = []
    for line in res.stdout.splitlines()[1:]:
        line = line.strip()
        if not line or "\t" not in line and " device " not in line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devices.append((parts[0], line))
    if not devices:
        raise RuntimeError("No connected ADB device found. Connect rooted Pixel 8a or pass --offline.")
    for serial, desc in devices:
        if "Pixel_8" in desc or "akita" in desc or "shiba" in desc:
            return serial
    return devices[0][0]


def _read_access_token(device: str) -> str:
    adb = str(ADB_BIN) if ADB_BIN.exists() else "adb"
    res = subprocess.run(
        [adb, "-s", device, "shell", f"su -c 'cat {TOKEN_PREFS_PATH}'"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    root = ET.fromstring(res.stdout.strip())
    for elem in root.findall("string"):
        if elem.attrib.get("name") == "access_token" and elem.text:
            return elem.text.strip()
    raise RuntimeError(f"No access_token found in {TOKEN_PREFS_PATH} on device {device}")


def _test_token(token: str) -> bool:
    req = urllib.request.Request(
        f"{LYFT_API_URL}?limit=1",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "citibike-android/1.0",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return False
        raise


def get_valid_access_token(device: str) -> str:
    token = _read_access_token(device)
    if _test_token(token):
        return token
    print("[*] Access token expired; launching Citi Bike app on Pixel 8a to refresh...")
    adb = str(ADB_BIN) if ADB_BIN.exists() else "adb"
    subprocess.run(
        [adb, "-s", device, "shell", f"monkey -p {CITIBIKE_PKG} -c android.intent.category.LAUNCHER 1"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    for _ in range(4):
        time.sleep(3)
        token = _read_access_token(device)
        if _test_token(token):
            print("[✓] OAuth access token refreshed.")
            return token
    raise RuntimeError("Citi Bike access token remained invalid (401) after launching app; check login on Pixel 8a.")


def fetch_lyft_rides(token: str, since_ms: int, max_pages: int = 80) -> List[Dict[str, Any]]:
    """Paginate Lyft last-mile ride history down to since_ms (ignoring spurious has_more=False)."""
    collected: Dict[str, Dict[str, Any]] = {}
    cursor: Optional[int] = None
    for page in range(1, max_pages + 1):
        url = f"{LYFT_API_URL}?limit=50"
        if cursor is not None:
            url += f"&start_time_ms={cursor}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": "citibike-android/1.0",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        batch = payload.get("data") or []
        if not batch:
            break
        oldest_in_batch = min(int(r.get("start_time_ms") or 0) for r in batch)
        for r in batch:
            rid = str(r.get("ride_id") or "").strip()
            if not rid:
                continue
            if r.get("is_cancelled_reservation") or r.get("ride_state") != "completed":
                continue
            st_ms = int(r.get("start_time_ms") or 0)
            et_ms = int(r.get("end_time_ms") or 0)
            if st_ms <= 0 or et_ms <= st_ms:
                continue
            if st_ms >= since_ms:
                collected[rid] = r
        next_cursor = payload.get("start_time_ms")
        next_cursor_int = int(next_cursor) if next_cursor is not None else oldest_in_batch
        if oldest_in_batch < since_ms:
            break
        if cursor is not None and next_cursor_int >= cursor:
            break
        cursor = next_cursor_int
    rides = sorted(collected.values(), key=lambda x: int(x["start_time_ms"]))
    return rides


def upsert_rides_db(rides_db_path: Path, rides: Sequence[Dict[str, Any]], purge_ocr_since_ms: Optional[int] = None) -> Tuple[int, int]:
    rides_db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(rides_db_path))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS citibike_rides (
            ride_id TEXT PRIMARY KEY,
            start_station_id TEXT,
            start_station_name TEXT,
            start_time_ms INTEGER,
            end_station_id TEXT,
            end_station_name TEXT,
            end_time_ms INTEGER,
            distance_miles REAL,
            duration_minutes REAL,
            rideable_type TEXT,
            rideable_name TEXT,
            raw_json TEXT
        )
    """)
    purged = 0
    if purge_ocr_since_ms is not None:
        cur = conn.execute(
            "DELETE FROM citibike_rides WHERE ride_id LIKE 'cb_%' AND start_time_ms >= ?",
            (purge_ocr_since_ms,),
        )
        purged = cur.rowcount or 0

    upserted = 0
    for r in rides:
        rid = str(r["ride_id"])
        st_ms = int(r["start_time_ms"])
        et_ms = int(r["end_time_ms"])
        dist_obj = r.get("distance") or {}
        dist_mi = float(dist_obj.get("value") or 0.0) if isinstance(dist_obj, dict) else 0.0
        dur_min = round((et_ms - st_ms) / 60000.0, 3)
        conn.execute(
            """
            INSERT INTO citibike_rides (
                ride_id, start_station_id, start_station_name, start_time_ms,
                end_station_id, end_station_name, end_time_ms,
                distance_miles, duration_minutes, rideable_type, rideable_name, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ride_id) DO UPDATE SET
                start_station_id = excluded.start_station_id,
                start_station_name = excluded.start_station_name,
                start_time_ms = excluded.start_time_ms,
                end_station_id = excluded.end_station_id,
                end_station_name = excluded.end_station_name,
                end_time_ms = excluded.end_time_ms,
                distance_miles = excluded.distance_miles,
                duration_minutes = excluded.duration_minutes,
                rideable_type = excluded.rideable_type,
                rideable_name = excluded.rideable_name,
                raw_json = excluded.raw_json
            """,
            (
                rid,
                r.get("start_station_id"),
                r.get("start_address"),
                st_ms,
                r.get("end_station_id"),
                r.get("end_address"),
                et_ms,
                dist_mi,
                dur_min,
                r.get("rideable_type"),
                r.get("rideable_name"),
                json.dumps(r, sort_keys=True),
            ),
        )
        upserted += 1
    conn.commit()
    conn.close()
    return upserted, purged


class StationResolver:
    """Resolves bike-share stations across live GBFS feeds, valid DB places, and retired catalogs."""

    def __init__(self, conn: sqlite3.Connection, fetch_live_gbfs: bool = True):
        self.conn = conn
        self.by_id: Dict[str, Dict[str, Any]] = {}
        self.by_norm: Dict[str, List[Dict[str, Any]]] = {}
        self.places_by_norm: Dict[str, List[Dict[str, Any]]] = {}
        self.valid_dock_places: List[Dict[str, Any]] = []
        self.spatial_cells: List[Tuple[float, float, int]] = []
        self._load_gbfs(fetch_live=fetch_live_gbfs)
        self._load_historical_catalog()
        self._load_places()

    def _register_gbfs_station(self, st: Dict[str, Any], network: str, brand: str) -> None:
        lat = st.get("lat")
        lon = st.get("lon") if st.get("lon") is not None else st.get("lng")
        name = (st.get("name") or "").strip()
        if not name or is_banned_fallback_coord(lat, lon):
            return
        entry = {
            "station_id": str(st.get("station_id") or "").strip() or None,
            "name": name,
            "lat": float(lat),
            "lng": float(lon),
            "network": network,
            "brand": brand,
        }
        if entry["station_id"]:
            self.by_id[entry["station_id"]] = entry
        norm = normalize_station_name(name)
        if norm:
            self.by_norm.setdefault(norm, []).append(entry)

    def _load_gbfs(self, fetch_live: bool) -> None:
        for network, brand, url, cache_path in GBFS_FEEDS:
            stations: List[Dict[str, Any]] = []
            if fetch_live:
                try:
                    with urllib.request.urlopen(url, timeout=15) as resp:
                        stations = json.loads(resp.read().decode("utf-8"))["data"]["stations"]
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(cache_path, "w", encoding="utf-8") as f:
                        json.dump(stations, f)
                except Exception as exc:
                    print(f"[!] Live GBFS fetch failed for {network} ({exc}); trying local cache...")
            if not stations and cache_path.exists():
                with open(cache_path, "r", encoding="utf-8") as f:
                    stations = json.load(f)
            for st in stations:
                self._register_gbfs_station(st, network, brand)
        print(f"[✓] Loaded {len(self.by_id):,} GBFS station UUIDs across NYC Citi Bike + Bay Wheels.")

    def _load_historical_catalog(self) -> None:
        if not HISTORICAL_CATALOG_PATH.exists():
            return
        with open(HISTORICAL_CATALOG_PATH, "r", encoding="utf-8") as f:
            items = json.load(f)
        for st in items:
            if not isinstance(st, dict):
                continue
            lat, lng = st.get("lat"), st.get("lng")
            name = (st.get("name") or "").strip()
            if not name or is_banned_fallback_coord(lat, lng):
                continue
            norm = normalize_station_name(name)
            if norm and norm not in self.by_norm:
                clean_name = re.sub(r"^(?:Citi Bike|Bay Wheels):\s*", "", name, flags=re.IGNORECASE).strip()
                self.by_norm.setdefault(norm, []).append(
                    {
                        "station_id": None,
                        "name": clean_name,
                        "lat": float(lat),
                        "lng": float(lng),
                        "network": "citibike",
                        "brand": "Citi Bike",
                    }
                )

    def _load_places(self) -> None:
        rows = self.conn.execute(
            """
            SELECT place_id, name, address, latitude, longitude, semantic_type, source
            FROM places
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
            """
        ).fetchall()
        for pid, name, addr, lat, lng, sem, src in rows:
            if not pid or pid.startswith(BANNED_SYNTHETIC_PREFIX) or is_banned_fallback_coord(lat, lng):
                continue
            dec = decode_place_id(pid)
            if dec:
                self.spatial_cells.append((float(lat), float(lng), dec[0]))
            is_dock = (
                (name and (name.startswith("Citi Bike:") or name.startswith("Bay Wheels:")))
                or sem in ("Citi Bike Station", "Bay Wheels Station")
                or src in ("citibike", "citibike_unique_canonical")
            )
            if is_dock:
                rec = {
                    "place_id": pid,
                    "name": name,
                    "address": addr or "",
                    "lat": float(lat),
                    "lng": float(lng),
                }
                self.valid_dock_places.append(rec)
                norm = normalize_station_name(name or "")
                if norm:
                    self.places_by_norm.setdefault(norm, []).append(rec)

    def _pick_gbfs_candidate(self, candidates: List[Dict[str, Any]], tz_name: Optional[str]) -> Dict[str, Any]:
        if len(candidates) == 1 or not tz_name:
            return candidates[0]
        want_west = "Los_Angeles" in tz_name or "Pacific" in tz_name
        for c in candidates:
            if want_west and c["lng"] < -100.0:
                return c
            if not want_west and c["lng"] > -100.0:
                return c
        return candidates[0]

    def resolve(self, station_id: Optional[str], station_name: Optional[str], tz_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        gbfs_match: Optional[Dict[str, Any]] = None
        if station_id and str(station_id) in self.by_id:
            gbfs_match = self.by_id[str(station_id)]

        norm = normalize_station_name(station_name or "")
        if not gbfs_match and norm and norm in self.by_norm:
            gbfs_match = self._pick_gbfs_candidate(self.by_norm[norm], tz_name)

        if gbfs_match:
            lat, lng = gbfs_match["lat"], gbfs_match["lng"]
            brand = gbfs_match["brand"]
            canon_name = f"{brand}: {gbfs_match['name']}"
            gbfs_norm = normalize_station_name(gbfs_match["name"])
        else:
            # Fallback to existing valid dock place with exact normalized name
            if norm and norm in self.places_by_norm:
                p = self.places_by_norm[norm][0]
                return p
            return None

        # 1. Try matching an existing valid dock place by normalized name within 250m
        for cand_norm in {gbfs_norm, norm}:
            for p in self.places_by_norm.get(cand_norm, []):
                if haversine_m(lat, lng, p["lat"], p["lng"]) <= 250.0:
                    return p

        # 2. Try matching an existing valid dock place within 60m
        best_place = None
        best_dist = 60.0
        for p in self.valid_dock_places:
            d = haversine_m(lat, lng, p["lat"], p["lng"])
            if d < best_dist:
                best_dist = d
                best_place = p
        if best_place:
            return best_place

        # 3. Mint a new canonical S2-cell-aligned ChIJ place in `places`
        new_pid = mint_canonical_place_id(lat, lng, gbfs_match.get("station_id") or gbfs_norm, self.spatial_cells)
        city = "San Francisco" if lng < -122.35 else ("Berkeley" if lng < -100.0 else "New York")
        sem_type = f"{brand} Station"
        self.conn.execute(
            """
            INSERT INTO places (place_id, name, address, latitude, longitude, category, semantic_type, city, source, visit_count)
            VALUES (?, ?, ?, ?, ?, 'Travel & Transit', ?, ?, 'citibike_gbfs', 0)
            ON CONFLICT(place_id) DO UPDATE SET
                name = excluded.name,
                latitude = excluded.latitude,
                longitude = excluded.longitude,
                category = 'Travel & Transit',
                semantic_type = excluded.semantic_type
            """,
            (new_pid, canon_name, gbfs_match["name"], lat, lng, sem_type, city),
        )
        rec = {"place_id": new_pid, "name": canon_name, "address": gbfs_match["name"], "lat": lat, "lng": lng}
        self.valid_dock_places.append(rec)
        self.places_by_norm.setdefault(gbfs_norm, []).append(rec)
        return rec


def format_iso_tz(ts: float, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz=tz).isoformat(timespec="seconds")


def reconcile_dates(
    conn: sqlite3.Connection,
    rides_by_date: Dict[str, List[Dict[str, Any]]],
    resolver: StationResolver,
    dry_run: bool = False,
) -> Dict[str, Any]:
    stats = {
        "dates_processed": 0,
        "rides_inserted": 0,
        "rides_skipped_unresolved": 0,
        "unresolved_stations": [],
        "snapped_rides": 0,
    }
    touched_place_ids: set[str] = set()
    c = conn.cursor()

    for date_str in sorted(rides_by_date.keys()):
        d_rides = sorted(rides_by_date[date_str], key=lambda x: x["start_ts"])
        resolved_rides: List[Dict[str, Any]] = []
        for r in d_rides:
            tz_name = r.get("time_zone") or "America/New_York"
            st_start = resolver.resolve(r.get("start_station_id"), r.get("start_station_name"), tz_name)
            st_end = resolver.resolve(r.get("end_station_id"), r.get("end_station_name"), tz_name)
            if not st_start or not st_end:
                stats["rides_skipped_unresolved"] += 1
                if not st_start:
                    stats["unresolved_stations"].append((date_str, r.get("ride_id"), "start", r.get("start_station_id"), r.get("start_station_name")))
                if not st_end:
                    stats["unresolved_stations"].append((date_str, r.get("ride_id"), "end", r.get("end_station_id"), r.get("end_station_name")))
                continue
            resolved_rides.append({**r, "st_start": st_start, "st_end": st_end})

        if not resolved_rides:
            continue

        stats["dates_processed"] += 1
        if dry_run:
            stats["rides_inserted"] += len(resolved_rides)
            continue

        # 1. Remove old citibike segments on this date (strictly source = 'citibike', plus any midnight-crossing keys)
        ride_keys = []
        for r in resolved_rides:
            rid_k = str(r["ride_id"])
            ride_keys.extend([f"citibike:{rid_k}:start_dock", f"citibike:{rid_k}:ride", f"citibike:{rid_k}:end_dock"])
        key_ph = ",".join("?" for _ in ride_keys)
        old_pids = [
            row[0]
            for row in c.execute(
                f"SELECT DISTINCT place_id FROM segments WHERE source = 'citibike' AND (date = ? OR source_key IN ({key_ph})) AND place_id IS NOT NULL",
                (date_str, *ride_keys),
            ).fetchall()
        ]
        touched_place_ids.update(old_pids)
        c.execute(
            f"""
            DELETE FROM segments
            WHERE source = 'citibike'
              AND (date = ? OR source_key IN ({key_ph}))
            """,
            (date_str, *ride_keys),
        )

        # 2. Fetch remaining legitimate L0 stays overlapping this day's ride span (excluding USER_MANUAL/USER_EDIT)
        min_ride_ts = min(float(r["start_ts"]) for r in resolved_rides) - 300.0
        max_ride_ts = max(float(r["end_ts"]) for r in resolved_rides) + 300.0
        kept_visits = [
            dict(r)
            for r in c.execute(
                """
                SELECT id, place_id, place_name, place_address, semantic_type, category, source,
                       start_ts, end_ts, duration_minutes, latitude, longitude, date
                FROM segments
                WHERE segment_type = 'visit' AND hierarchy_level = 0
                  AND source NOT IN ('USER_MANUAL', 'USER_EDIT')
                  AND start_ts < ? AND end_ts > ?
                ORDER BY start_ts ASC
                """,
                (max_ride_ts, min_ride_ts),
            ).fetchall()
        ]

        # 2b. If a long L0 stay completely encloses rides (e.g., Google Timeline merged Home across
        # a morning bike trip), split/trim the stay around the rides so zero L0 overlaps exist
        # WITHOUT dropping the post-ride tail of the stay.
        for kv in list(kept_visits):
            kv_st = float(kv["start_ts"])
            kv_et = float(kv["end_ts"])
            enclosing = [
                r for r in resolved_rides
                if kv_st + 180.0 < float(r["start_ts"]) - 15.0 and float(r["end_ts"]) + 15.0 < kv_et - 180.0
            ]
            if not enclosing:
                continue
            kv_tz = ZoneInfo(get_timezone_name(kv["latitude"], kv["longitude"]) or "America/New_York")
            first_start = float(enclosing[0]["start_ts"]) - 15.0
            # Trim original stay to end when user departed on first enclosed ride
            c.execute(
                "UPDATE segments SET end_ts = ?, end_time = ?, duration_minutes = ROUND((? - start_ts) / 60.0, 2) WHERE id = ?",
                (first_start, format_iso_tz(first_start, kv_tz), first_start, kv["id"]),
            )
            kv["end_ts"] = first_start
            # Resume stay after rides (preserving tails within 2.5km walking/transit return OR any >=30m final tail)
            for idx, r in enumerate(enclosing):
                r_end = float(r["end_ts"]) + 15.0
                is_last = idx + 1 == len(enclosing)
                next_bound = float(enclosing[idx + 1]["start_ts"]) - 15.0 if not is_last else kv_et
                rem_sec = next_bound - r_end
                if rem_sec < 300.0:
                    continue
                if kv["latitude"] is not None and kv["longitude"] is not None:
                    dock_dist = haversine_m(float(kv["latitude"]), float(kv["longitude"]), r["st_end"]["lat"], r["st_end"]["lng"])
                    if dock_dist > 2500.0 and not (is_last and rem_sec >= 1800.0):
                        continue
                dt_res = datetime.fromtimestamp(r_end, tz=kv_tz)
                cur_res = c.execute(
                    """
                    INSERT INTO segments (
                        segment_type, activity_type, place_id, place_name, place_address,
                        start_ts, end_ts, duration_minutes, latitude, longitude,
                        source, category, semantic_type, date, year, month, day, start_time, end_time
                    ) VALUES ('visit', NULL, ?, ?, ?, ?, ?, ROUND((? - ?) / 60.0, 2), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kv["place_id"], kv["place_name"], kv["place_address"],
                        r_end, next_bound, next_bound, r_end,
                        kv["latitude"], kv["longitude"],
                        kv["source"], kv["category"], kv["semantic_type"],
                        dt_res.strftime("%Y-%m-%d"), dt_res.year, dt_res.month, dt_res.day,
                        format_iso_tz(r_end, kv_tz), format_iso_tz(next_bound, kv_tz),
                    ),
                )
                kept_visits.append({**kv, "id": cur_res.lastrowid, "start_ts": r_end, "end_ts": next_bound})

        time_cursor: Optional[float] = None
        new_activity_ids: List[int] = []

        for idx_r, r in enumerate(resolved_rides):
            st_start = r["st_start"]
            st_end = r["st_end"]
            tz_name = r.get("time_zone") or get_timezone_name(st_start["lat"], st_start["lng"]) or "America/New_York"
            tz = ZoneInfo(tz_name)

            r_sts = float(r["start_ts"])
            r_ets = float(r["end_ts"])
            if r_ets <= r_sts:
                r_ets = r_sts + max(60.0, float(r.get("duration_min") or 1.0) * 60.0)

            # Lyft's API rounds end_time_ms up to whole minutes; during rapid dock-hopping
            # (e.g. Bike Angels), clamp end_ts so we respect the next ride's exact unlock start_ts.
            if idx_r + 1 < len(resolved_rides):
                next_r_sts = float(resolved_rides[idx_r + 1]["start_ts"])
                max_end_before_next = next_r_sts - 30.0
                if r_ets > max_end_before_next and max_end_before_next > r_sts + 15.0:
                    r_ets = max_end_before_next

            dock_s_start = r_sts - 15.0
            if time_cursor is not None and dock_s_start < time_cursor:
                dock_s_start = time_cursor
            dock_s_end = dock_s_start + 15.0
            act_start = dock_s_end
            act_end = max(act_start + 15.0, r_ets)
            dock_e_start = act_end
            dock_e_end = dock_e_start + 15.0

            # Trim tiny boundary overlaps (<= 180s) on adjacent stays using exact dock timestamps
            for kv in kept_visits:
                kv_st = float(kv["start_ts"])
                kv_et = float(kv["end_ts"])
                kv_tz = ZoneInfo(get_timezone_name(kv["latitude"], kv["longitude"]) or tz_name)
                # Stay tail slightly overlaps ride start
                if kv_st < dock_s_start < kv_et <= dock_s_start + 180.0 and (dock_s_start - kv_st) >= 60.0:
                    c.execute(
                        "UPDATE segments SET end_ts = ?, end_time = ?, duration_minutes = ROUND((? - start_ts) / 60.0, 2) WHERE id = ?",
                        (dock_s_start, format_iso_tz(dock_s_start, kv_tz), dock_s_start, kv["id"]),
                    )
                    kv["end_ts"] = dock_s_start
                # Stay head slightly overlaps ride end (update date/year/month/day if crossing midnight)
                elif dock_e_end - 180.0 <= kv_st < dock_e_end < kv_et and (kv_et - dock_e_end) >= 60.0:
                    dt_head = datetime.fromtimestamp(dock_e_end, tz=kv_tz)
                    c.execute(
                        "UPDATE segments SET start_ts = ?, start_time = ?, date = ?, year = ?, month = ?, day = ?, duration_minutes = ROUND((end_ts - ?) / 60.0, 2) WHERE id = ?",
                        (
                            dock_e_end, format_iso_tz(dock_e_end, kv_tz),
                            dt_head.strftime("%Y-%m-%d"), dt_head.year, dt_head.month, dt_head.day,
                            dock_e_end, kv["id"],
                        ),
                    )
                    kv["start_ts"] = dock_e_end
                # Short mislabeled dwell (< 2 min) inside ride window -> remove (already excludes USER_MANUAL/USER_EDIT)
                elif (kv_et - kv_st) < 120.0 and kv_st < dock_e_end and kv_et > dock_s_start:
                    c.execute("DELETE FROM segments WHERE id = ?", (kv["id"],))
                    kv["start_ts"] = -1.0
                    kv["end_ts"] = -1.0

            # Delete or split overlapping non-citibike activities (preserving USER_MANUAL/USER_EDIT and right suffixes!)
            overlapping_acts = c.execute(
                """
                SELECT id, start_ts, end_ts, latitude, longitude, end_lat, end_lng,
                       activity_type, distance_meters, source, category, semantic_type, city
                FROM segments
                WHERE segment_type = 'activity'
                  AND source NOT IN ('citibike', 'USER_MANUAL', 'USER_EDIT')
                  AND start_ts < ? AND end_ts > ?
                """,
                (dock_e_end, dock_s_start),
            ).fetchall()
            for act_row in overlapping_acts:
                act_id, act_s, act_e, alat, alng, aelat, aelng, atype, adist, asrc, acat, asem, acity = act_row
                act_s, act_e = float(act_s), float(act_e)
                overlap_len = min(act_e, dock_e_end) - max(act_s, dock_s_start)
                act_total = act_e - act_s
                act_tz = ZoneInfo(get_timezone_name(alat, alng) or tz_name)
                has_left = act_s < dock_s_start and (dock_s_start - act_s) >= 15.0
                has_right = act_e > dock_e_end and (act_e - dock_e_end) >= 15.0
                if act_total <= 0 or (not has_left and not has_right) or ((overlap_len / act_total) >= 0.45 and not (has_left and has_right)):
                    c.execute("DELETE FROM segments WHERE id = ?", (act_id,))
                elif has_left and has_right:
                    # Enclosing activity: trim left prefix in-place AND insert right suffix
                    c.execute(
                        "UPDATE segments SET end_ts = ?, end_time = ?, duration_minutes = ROUND((? - start_ts) / 60.0, 2) WHERE id = ?",
                        (dock_s_start, format_iso_tz(dock_s_start, act_tz), dock_s_start, act_id),
                    )
                    dt_suf = datetime.fromtimestamp(dock_e_end, tz=act_tz)
                    suf_dur = round((act_e - dock_e_end) / 60.0, 2)
                    c.execute(
                        """
                        INSERT INTO segments (
                            segment_type, activity_type, start_ts, end_ts, duration_minutes,
                            latitude, longitude, end_lat, end_lng, distance_meters,
                            source, category, semantic_type, city, date, year, month, day, start_time, end_time
                        ) VALUES ('activity', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            atype, dock_e_end, act_e, suf_dur,
                            st_end["lat"], st_end["lng"], aelat, aelng,
                            round((adist or 0.0) * ((act_e - dock_e_end) / act_total), 1) if act_total > 0 else 0.0,
                            asrc, acat, asem, acity,
                            dt_suf.strftime("%Y-%m-%d"), dt_suf.year, dt_suf.month, dt_suf.day,
                            format_iso_tz(dock_e_end, act_tz), format_iso_tz(act_e, act_tz),
                        ),
                    )
                elif has_left:
                    c.execute(
                        "UPDATE segments SET end_ts = ?, end_time = ?, duration_minutes = ROUND((? - start_ts) / 60.0, 2) WHERE id = ?",
                        (dock_s_start, format_iso_tz(dock_s_start, act_tz), dock_s_start, act_id),
                    )
                elif has_right:
                    dt_head = datetime.fromtimestamp(dock_e_end, tz=act_tz)
                    c.execute(
                        "UPDATE segments SET start_ts = ?, start_time = ?, date = ?, year = ?, month = ?, day = ?, duration_minutes = ROUND((end_ts - ?) / 60.0, 2) WHERE id = ?",
                        (
                            dock_e_end, format_iso_tz(dock_e_end, act_tz),
                            dt_head.strftime("%Y-%m-%d"), dt_head.year, dt_head.month, dt_head.day,
                            dock_e_end, act_id,
                        ),
                    )
                else:
                    c.execute("DELETE FROM segments WHERE id = ?", (act_id,))

            time_cursor = dock_e_end
            dist_mi = float(r.get("distance_mi") or 0.0)
            dist_m = round(dist_mi * 1609.34, 2) if dist_mi > 0 else round(
                haversine_m(st_start["lat"], st_start["lng"], st_end["lat"], st_end["lng"]), 2
            )

            dt_ds = datetime.fromtimestamp(dock_s_start, tz=tz)
            dt_act = datetime.fromtimestamp(act_start, tz=tz)
            dt_de = datetime.fromtimestamp(dock_e_start, tz=tz)
            rid = str(r["ride_id"])
            sem_station = "Bay Wheels Station" if st_start["name"].startswith("Bay Wheels:") else "Citi Bike Station"

            # Origin dock visit (15s) — date derived from dock_s_start
            c.execute(
                """
                INSERT INTO segments (
                    segment_type, activity_type, place_id, place_name, place_address,
                    start_ts, end_ts, duration_minutes, latitude, longitude,
                    source, source_key, category, semantic_type, date, year, month, day, start_time, end_time
                ) VALUES ('visit', NULL, ?, ?, ?, ?, ?, 0.25, ?, ?, 'citibike', ?, 'Travel & Transit', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    st_start["place_id"], st_start["name"], st_start["address"],
                    dock_s_start, dock_s_end, st_start["lat"], st_start["lng"],
                    f"citibike:{rid}:start_dock", sem_station,
                    dt_ds.strftime("%Y-%m-%d"), dt_ds.year, dt_ds.month, dt_ds.day,
                    format_iso_tz(dock_s_start, tz), format_iso_tz(dock_s_end, tz),
                ),
            )
            touched_place_ids.add(st_start["place_id"])

            # Cycling activity — date derived from act_start
            dur_min = round((act_end - act_start) / 60.0, 2)
            cur_act = c.execute(
                """
                INSERT INTO segments (
                    segment_type, activity_type, place_id, place_name, place_address,
                    start_ts, end_ts, duration_minutes, latitude, longitude, end_lat, end_lng,
                    distance_meters, source, source_key, category, semantic_type, date, year, month, day, start_time, end_time
                ) VALUES ('activity', 'CYCLING', NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'citibike', ?, 'Travel & Transit', 'Bicycle Ride', ?, ?, ?, ?, ?, ?)
                """,
                (
                    act_start, act_end, dur_min,
                    st_start["lat"], st_start["lng"], st_end["lat"], st_end["lng"],
                    dist_m, f"citibike:{rid}:ride",
                    dt_act.strftime("%Y-%m-%d"), dt_act.year, dt_act.month, dt_act.day,
                    format_iso_tz(act_start, tz), format_iso_tz(act_end, tz),
                ),
            )
            new_activity_ids.append(int(cur_act.lastrowid))

            # Destination dock visit (15s) — date derived from dock_e_start (fixes midnight-crossing drift!)
            c.execute(
                """
                INSERT INTO segments (
                    segment_type, activity_type, place_id, place_name, place_address,
                    start_ts, end_ts, duration_minutes, latitude, longitude,
                    source, source_key, category, semantic_type, date, year, month, day, start_time, end_time
                ) VALUES ('visit', NULL, ?, ?, ?, ?, ?, 0.25, ?, ?, 'citibike', ?, 'Travel & Transit', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    st_end["place_id"], st_end["name"], st_end["address"],
                    dock_e_start, dock_e_end, st_end["lat"], st_end["lng"],
                    f"citibike:{rid}:end_dock", sem_station,
                    dt_de.strftime("%Y-%m-%d"), dt_de.year, dt_de.month, dt_de.day,
                    format_iso_tz(dock_e_start, tz), format_iso_tz(dock_e_end, tz),
                ),
            )
            touched_place_ids.add(st_end["place_id"])
            stats["rides_inserted"] += 1

        conn.commit()

        # Snap newly inserted cycling activities via path_engine
        if new_activity_ids:
            placeholders = ",".join("?" for _ in new_activity_ids)
            act_rows = [
                dict(row)
                for row in c.execute(
                    f"""
                    SELECT id, segment_type, activity_type, start_ts, end_ts,
                           latitude, longitude, end_lat, end_lng, distance_meters,
                           path_points_json, has_snapped_path, path_source
                    FROM segments WHERE id IN ({placeholders})
                    """,
                    new_activity_ids,
                ).fetchall()
            ]
            snapped_count = path_engine.snap_day_segments_on_demand(
                str(TIMELINE_DB),
                act_rows,
                cache_db_path=str(SNAPPED_CACHE_DB),
                max_segments_per_request=max(12, len(act_rows)),
            )
            stats["snapped_rides"] += int(snapped_count or 0)

    if not dry_run and touched_place_ids:
        refresh_place_metrics(conn, touched_place_ids)
        conn.commit()

    return stats


def refresh_place_metrics(conn: sqlite3.Connection, place_ids: Sequence[str] | set[str]) -> None:
    c = conn.cursor()
    for pid in place_ids:
        row = c.execute(
            """
            SELECT COUNT(*), MIN(start_time), MAX(end_time), MAX(date)
            FROM segments
            WHERE place_id = ? AND segment_type = 'visit'
            """,
            (pid,),
        ).fetchone()
        vc, fv, lv, lvd = row if row else (0, None, None, None)
        c.execute(
            """
            UPDATE places
            SET visit_count = ?, first_visit_time = ?, last_visit_time = ?, latest_visit_date = ?
            WHERE place_id = ?
            """,
            (int(vc or 0), fv, lv, lvd, pid),
        )


def load_rides_from_db_for_dates(rides_db_path: Path, target_dates: set[str]) -> Dict[str, List[Dict[str, Any]]]:
    conn = sqlite3.connect(str(rides_db_path))
    rows = conn.execute(
        """
        SELECT ride_id, start_station_id, start_station_name, start_time_ms,
               end_station_id, end_station_name, end_time_ms, distance_miles, duration_minutes, raw_json
        FROM citibike_rides
        ORDER BY start_time_ms ASC
        """
    ).fetchall()
    conn.close()
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for rid, sid, sname, st_ms, eid, ename, et_ms, dist_mi, dur_min, raw_json in rows:
        if not st_ms or not et_ms:
            continue
        tz_name = "America/New_York"
        if raw_json:
            try:
                rj = json.loads(raw_json)
                if rj.get("time_zone"):
                    tz_name = rj["time_zone"]
            except Exception:
                pass
        # Heuristic for older Bay Wheels rows without time_zone in raw_json
        if any(k in (sname or "") or k in (ename or "") for k in ("BART", "Shattuck", "San Pablo", "North Point", "Steuart", "Delaware St")):
            tz_name = "America/Los_Angeles"
        tz = ZoneInfo(tz_name)
        st_ts = float(st_ms) / 1000.0
        et_ts = float(et_ms) / 1000.0
        d_str = datetime.fromtimestamp(st_ts, tz=tz).strftime("%Y-%m-%d")
        # Also match if UTC/NY date was in target_dates (for Bay Wheels rides previously mis-dated in NY TZ)
        ny_d_str = datetime.fromtimestamp(st_ts, tz=ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        if d_str in target_dates or ny_d_str in target_dates:
            by_date.setdefault(d_str, []).append(
                {
                    "ride_id": str(rid),
                    "start_station_id": sid,
                    "start_station_name": sname,
                    "end_station_id": eid,
                    "end_station_name": ename,
                    "start_ts": st_ts,
                    "end_ts": et_ts,
                    "distance_mi": float(dist_mi or 0.0),
                    "duration_min": float(dur_min or 0.0),
                    "time_zone": tz_name,
                }
            )
    return by_date


def trim_citibike_visit_overlaps(conn: sqlite3.Connection) -> int:
    """Trim any L0 non-citibike visit whose start/end slightly overlaps a citibike dock."""
    c = conn.cursor()
    rows = c.execute(
        """
        SELECT v.id, v.start_ts, v.end_ts, v.latitude, v.longitude,
               cb.start_ts AS cb_st, cb.end_ts AS cb_et
        FROM segments v
        JOIN segments cb ON cb.source = 'citibike' AND cb.segment_type = 'visit'
          AND v.start_ts < cb.end_ts AND cb.start_ts < v.end_ts
        WHERE v.segment_type = 'visit' AND v.hierarchy_level = 0 AND v.source != 'citibike'
          AND v.date >= '2020-01-01'
        ORDER BY v.id, cb.start_ts
        """
    ).fetchall()
    trimmed = 0
    seen: set[int] = set()
    for r in rows:
        vid = int(r["id"])
        if vid in seen:
            continue
        seen.add(vid)
        vst, vet = float(r["start_ts"]), float(r["end_ts"])
        cst, cet = float(r["cb_st"]), float(r["cb_et"])
        tz = ZoneInfo(get_timezone_name(r["latitude"], r["longitude"]) or "America/New_York")
        if vst < cst < vet <= cst + 300.0 and (cst - vst) >= 60.0:
            c.execute(
                "UPDATE segments SET end_ts = ?, end_time = ?, duration_minutes = ROUND((? - start_ts) / 60.0, 2) WHERE id = ?",
                (cst, format_iso_tz(cst, tz), cst, vid),
            )
            trimmed += 1
        elif cet - 300.0 <= vst < cet < vet and (vet - cet) >= 60.0:
            c.execute(
                "UPDATE segments SET start_ts = ?, start_time = ?, duration_minutes = ROUND((end_ts - ?) / 60.0, 2) WHERE id = ?",
                (cet, format_iso_tz(cet, tz), cet, vid),
            )
            trimmed += 1
    if trimmed:
        conn.commit()
    return trimmed


def cleanup_corrupted_places_and_casing(conn: sqlite3.Connection) -> Dict[str, int]:
    c = conn.cursor()
    # Normalize legacy lowercase 'cycling' and 'Transit' on citibike segments
    c.execute("UPDATE segments SET activity_type = 'CYCLING' WHERE source = 'citibike' AND activity_type = 'cycling'")
    fixed_casing = c.rowcount or 0
    c.execute("UPDATE segments SET category = 'Travel & Transit' WHERE source = 'citibike' AND category = 'Transit'")
    fixed_cat = c.rowcount or 0
    c.execute("UPDATE places SET category = 'Travel & Transit' WHERE (name LIKE 'Citi Bike:%' OR name LIKE 'Bay Wheels:%') AND category = 'Transit'")
    # Delete orphaned corrupted ChIJg0cFWRJZwokR% Citi Bike places with 0 remaining segments
    c.execute(
        """
        DELETE FROM places
        WHERE place_id LIKE 'ChIJg0cFWRJZwokR%'
          AND (name LIKE 'Citi Bike:%' OR name LIKE 'Bay Wheels:%')
          AND place_id NOT IN (SELECT DISTINCT place_id FROM segments WHERE place_id IS NOT NULL)
        """
    )
    purged_places = c.rowcount or 0
    # Refresh visit metrics on all Citi Bike / Bay Wheels places
    dock_pids = [
        row[0]
        for row in c.execute(
            "SELECT place_id FROM places WHERE name LIKE 'Citi Bike:%' OR name LIKE 'Bay Wheels:%'"
        ).fetchall()
    ]
    refresh_place_metrics(conn, dock_pids)
    conn.commit()
    return {"fixed_casing": fixed_casing, "fixed_category": fixed_cat, "purged_corrupted_places": purged_places}


def main() -> int:
    parser = argparse.ArgumentParser(description="Canonical API-based Citi Bike & Bay Wheels timeline sync.")
    parser.add_argument("--since", help="Sync rides since YYYY-MM-DD (default: latest authentic ride in citibike_rides.db minus 2 days).")
    parser.add_argument("--date", help="Reconcile a single YYYY-MM-DD date from local citibike_rides.db (implies --offline).")
    parser.add_argument("--device", help="Explicit ADB device serial.")
    parser.add_argument("--offline", action="store_true", help="Skip Lyft API fetch; reconcile/repair from local DB only.")
    parser.add_argument("--repair-historical", action="store_true", help="Also repair historical fallback-coord / Bay Wheels dates and purge corrupted dock places.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be synced without modifying timeline_viewer.db.")
    args = parser.parse_args()

    print("=" * 64)
    print("[*] Citi Bike & Bay Wheels Canonical API Sync")
    print("=" * 64)

    conn = sqlite3.connect(str(TIMELINE_DB))
    conn.row_factory = sqlite3.Row

    affected_dates: set[str] = set()
    rides_by_date: Dict[str, List[Dict[str, Any]]] = {}

    if args.date:
        args.offline = True

    if not args.offline:
        if args.since:
            since_dt = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            since_ms = int(since_dt.timestamp() * 1000)
        else:
            # Default: resume from 48h before the newest non-OCR ride in citibike_rides.db
            since_ms = int(datetime(2026, 8, 28, tzinfo=timezone.utc).timestamp() * 1000)
            if RIDES_DB.exists():
                rc = sqlite3.connect(str(RIDES_DB))
                row = rc.execute("SELECT MAX(start_time_ms) FROM citibike_rides WHERE ride_id NOT LIKE 'cb_%'").fetchone()
                rc.close()
                if row and row[0]:
                    since_ms = int(row[0]) - 2 * 86400 * 1000

        device = find_adb_device(args.device)
        print(f"[*] Using ADB device: {device}")
        token = get_valid_access_token(device)
        since_iso = datetime.fromtimestamp(since_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        print(f"[*] Fetching completed rides from Lyft API since {since_iso}...")
        api_rides = fetch_lyft_rides(token, since_ms)
        print(f"[✓] Fetched {len(api_rides)} authentic completed rides from Lyft API.")

        if not args.dry_run:
            upserted, purged = upsert_rides_db(RIDES_DB, api_rides, purge_ocr_since_ms=since_ms)
            print(f"[✓] Persisted {upserted} rides into {RIDES_DB.name} (purged {purged} legacy OCR cb_* rows).")

        for r in api_rides:
            tz_name = r.get("time_zone") or "America/New_York"
            tz = ZoneInfo(tz_name)
            st_ts = float(r["start_time_ms"]) / 1000.0
            et_ts = float(r["end_time_ms"]) / 1000.0
            d_str = datetime.fromtimestamp(st_ts, tz=tz).strftime("%Y-%m-%d")
            dist_obj = r.get("distance") or {}
            dist_mi = float(dist_obj.get("value") or 0.0) if isinstance(dist_obj, dict) else 0.0
            affected_dates.add(d_str)
            rides_by_date.setdefault(d_str, []).append(
                {
                    "ride_id": str(r["ride_id"]),
                    "start_station_id": r.get("start_station_id"),
                    "start_station_name": r.get("start_address"),
                    "end_station_id": r.get("end_station_id"),
                    "end_station_name": r.get("end_address"),
                    "start_ts": st_ts,
                    "end_ts": et_ts,
                    "distance_mi": dist_mi,
                    "duration_min": (et_ts - st_ts) / 60.0,
                    "time_zone": tz_name,
                }
            )

    if args.date and RIDES_DB.exists():
        for d_str, rlist in load_rides_from_db_for_dates(RIDES_DB, {args.date}).items():
            rides_by_date.setdefault(d_str, []).extend(rlist)
            affected_dates.add(d_str)

    if args.offline and args.since and RIDES_DB.exists():
        since_dt = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        since_ms = int(since_dt.timestamp() * 1000)
        rc = sqlite3.connect(str(RIDES_DB))
        date_rows = rc.execute(
            "SELECT DISTINCT date(start_time_ms/1000, 'unixepoch', 'localtime') FROM citibike_rides WHERE start_time_ms >= ?",
            (since_ms,),
        ).fetchall()
        rc.close()
        offline_dates = {r[0] for r in date_rows if r[0]}
        if offline_dates:
            for d_str, rlist in load_rides_from_db_for_dates(RIDES_DB, offline_dates).items():
                rides_by_date.setdefault(d_str, []).extend(rlist)
                affected_dates.add(d_str)

    if args.repair_historical:
        bad_dates = {
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT date FROM segments
                WHERE source = 'citibike'
                  AND place_id LIKE 'ChIJg0cFWRJZwokR%'
                """
            ).fetchall()
        }
        hist_dates = bad_dates - affected_dates
        if hist_dates and RIDES_DB.exists():
            print(f"[*] Repairing {len(hist_dates)} historical corrupted dates: {sorted(hist_dates)}")
            hist_rides = load_rides_from_db_for_dates(RIDES_DB, hist_dates)
            for d_str, rlist in hist_rides.items():
                rides_by_date.setdefault(d_str, []).extend(rlist)

    resolver = StationResolver(conn, fetch_live_gbfs=True)
    stats = reconcile_dates(conn, rides_by_date, resolver, dry_run=args.dry_run)
    print(
        f"[✓] Reconciled {stats['rides_inserted']} rides across {stats['dates_processed']} dates "
        f"(snapped {stats['snapped_rides']} routes, skipped {stats['rides_skipped_unresolved']} unresolved)."
    )
    if stats["unresolved_stations"]:
        print("[!] Unresolved stations (skipped, NEVER fell back to fake coords):")
        for item in stats["unresolved_stations"]:
            print("   ", item)

    if not args.dry_run:
        trimmed = trim_citibike_visit_overlaps(conn)
        if trimmed:
            print(f"[✓] Trimmed {trimmed} L0 visit boundary overlap(s) against Citi Bike docks.")

    if not args.dry_run and args.repair_historical:
        clean_stats = cleanup_corrupted_places_and_casing(conn)
        print(
            f"[✓] Cleanup: normalized {clean_stats['fixed_casing']} activity_type rows, "
            f"{clean_stats['fixed_category']} category rows, purged {clean_stats['purged_corrupted_places']} corrupted dock places."
        )

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

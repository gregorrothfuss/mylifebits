#!/usr/bin/env python3
"""Trigger Google Maps Timeline E2EE Cloud Backup import from Pixel 10 onto rooted Pixel 8a.

Uses ADB + uiautomator XML inspection (no hardcoded brittle coordinates) to:
1. Wake Pixel 8a and open Google Maps Timeline.
2. Tap the Backup cloud icon.
3. Open the overflow menu on the "Pixel 10" backup row.
4. Tap "Import" -> confirm "Import" -> wait for import completion.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

WORKSPACE_DIR = Path(__file__).resolve().parent.parent
ADB_BIN = WORKSPACE_DIR / "platform-tools" / "adb"
BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def adb(args: list[str], serial: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
    cmd = [str(ADB_BIN)]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return res.returncode, res.stdout, res.stderr


def resolve_serial(preferred: str | None = None) -> str:
    if preferred:
        return preferred
    code, out, _ = adb(["devices", "-l"])
    if code != 0:
        raise RuntimeError("adb devices failed")
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    raise RuntimeError("No ADB devices connected")


def parse_bounds(bounds: str) -> tuple[int, int, int, int] | None:
    m = BOUNDS_RE.match(bounds or "")
    if not m:
        return None
    return tuple(int(v) for v in m.groups())  # type: ignore[return-value]


def dump_ui(serial: str) -> ET.Element | None:
    adb(["shell", "uiautomator", "dump", "/sdcard/window_dump.xml"], serial, timeout=15)
    code, out, _ = adb(["shell", "cat", "/sdcard/window_dump.xml"], serial, timeout=10)
    if code != 0 or "<hierarchy" not in out:
        return None
    try:
        return ET.fromstring(out[out.index("<hierarchy") :])
    except ET.ParseError:
        return None


def find_node(
    root: ET.Element,
    *,
    text_exact: str | None = None,
    text_contains: str | None = None,
    desc_contains: str | None = None,
    clickable_only: bool = False,
) -> tuple[ET.Element, tuple[int, int, int, int]] | None:
    for node in root.iter("node"):
        if clickable_only and node.attrib.get("clickable") != "true":
            continue
        t = node.attrib.get("text", "")
        d = node.attrib.get("content-desc", "")
        if text_exact is not None and t.strip().lower() != text_exact.lower():
            continue
        if text_contains is not None and text_contains.lower() not in t.lower():
            continue
        if desc_contains is not None and desc_contains.lower() not in d.lower():
            continue
        b = parse_bounds(node.attrib.get("bounds", ""))
        if b:
            return node, b
    return None


def tap_center(serial: str, bounds: tuple[int, int, int, int], label: str) -> None:
    x = (bounds[0] + bounds[2]) // 2
    y = (bounds[1] + bounds[3]) // 2
    print(f"[*] Tapping {label} at ({x}, {y})")
    adb(["shell", "input", "tap", str(x), str(y)], serial)


def wait_for_node(serial: str, timeout_s: int = 20, **kwargs) -> tuple[ET.Element, tuple[int, int, int, int]] | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        root = dump_ui(serial)
        if root is not None:
            hit = find_node(root, **kwargs)
            if hit:
                return hit
        time.sleep(2)
    return None


def dismiss_interruptions(serial: str, root: ET.Element | None) -> ET.Element | None:
    if root is None:
        return None
    not_now = find_node(root, text_exact="Not now", clickable_only=True)
    if not_now:
        tap_center(serial, not_now[1], "Dismiss 'Not now'")
        time.sleep(1)
        return dump_ui(serial)
    return root


def _install_odlh_db(serial: str, local_db: Path, owner: str, selinux_ctx: str) -> None:
    """Stop Maps + GMS cleanly, swap odlh-storage.db with exact owner/SELinux context, and wait for respawn."""
    code, _, err = adb(["push", str(local_db), "/sdcard/Download/odlh-cleaned-tmp.db"], serial, timeout=60)
    if code != 0:
        raise RuntimeError(f"Failed to push odlh-storage.db: {err.strip()}")

    swap_cmd = (
        "am force-stop com.google.android.apps.maps; "
        "PIDS=$(pidof com.google.android.gms com.google.android.gms.persistent com.google.android.gms.ui || true); "
        "for p in $PIDS; do kill -9 $p 2>/dev/null || true; done; "
        "sleep 1; "
        "cp /sdcard/Download/odlh-cleaned-tmp.db /data/data/com.google.android.gms/databases/odlh-storage.db; "
        "rm -f /data/data/com.google.android.gms/databases/odlh-storage.db-journal "
        "/data/data/com.google.android.gms/databases/odlh-storage.db-wal "
        "/data/data/com.google.android.gms/databases/odlh-storage.db-shm; "
        f"chown {owner} /data/data/com.google.android.gms/databases/odlh-storage.db; "
        "chmod 660 /data/data/com.google.android.gms/databases/odlh-storage.db; "
        f"chcon {selinux_ctx} /data/data/com.google.android.gms/databases/odlh-storage.db"
    )
    adb(["shell", f"su -c '{swap_cmd}'"], serial, timeout=30)
    adb(["shell", "rm -f /sdcard/Download/odlh-cleaned-tmp.db"], serial)
    time.sleep(6)


def _count_odlh_rows_since(serial: str, cutoff_ts: int) -> int:
    """Pull odlh-storage.db (+WAL/SHM) to a temp dir and count rows >= cutoff_ts."""
    with tempfile.TemporaryDirectory(prefix="odlh_verify_") as tmpdir:
        tmp_path = Path(tmpdir)
        local_db = tmp_path / "odlh-storage.db"
        adb(["shell", "rm -rf /sdcard/Download/odlh_verify_tmp && mkdir -p /sdcard/Download/odlh_verify_tmp"], serial)
        adb(
            [
                "shell",
                "su -c 'cp /data/data/com.google.android.gms/databases/odlh-storage.db* /sdcard/Download/odlh_verify_tmp/ && chmod -R 666 /sdcard/Download/odlh_verify_tmp'",
            ],
            serial,
            timeout=30,
        )
        code, _, _ = adb(["pull", "/sdcard/Download/odlh_verify_tmp/.", str(tmp_path)], serial, timeout=60)
        adb(["shell", "rm -rf /sdcard/Download/odlh_verify_tmp"], serial)
        if code != 0 or not local_db.exists():
            return -1
        conn = sqlite3.connect(local_db)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM semantic_segment_table WHERE start_timestamp_seconds >= ?;",
                (cutoff_ts,),
            ).fetchone()[0]
        finally:
            conn.close()


def purge_recent_days_root(serial: str, days: int) -> tuple[int, int, Path | None, str, str]:
    """Purge the rolling last `days` from Pixel 8a's odlh-storage.db via root so Pixel 10
    finalized edits aren't skipped by Google Maps's per-day collision rule.
    Saves a rollback backup before swapping; returns (cutoff_ts, before_count, backup_path, owner, selinux_ctx).
    """
    if days <= 0:
        return 0, 0, None, "", ""
    # Align cutoff to local midnight `days` ago so overnight visits starting on cutoff-1 aren't orphaned
    local_now = time.localtime()
    today_midnight = int(time.mktime((local_now.tm_year, local_now.tm_mon, local_now.tm_mday, 0, 0, 0, 0, 0, -1)))
    cutoff_ts = today_midnight - (days - 1) * 86400
    print(f"[*] Purging rolling {days}-day window (start_timestamp_seconds >= {cutoff_ts}) from Pixel 8a odlh-storage.db...")

    # Detect live UID:GID and SELinux context before touching the DB
    _, stat_out, _ = adb(
        ["shell", "su -c 'stat -c \"%u:%g\" /data/data/com.google.android.gms/databases/odlh-storage.db'"],
        serial,
        timeout=15,
    )
    owner = stat_out.strip() or "u0_a180:u0_a180"
    _, selinux_out, _ = adb(
        ["shell", "su -c 'ls -Z /data/data/com.google.android.gms/databases/odlh-storage.db'"],
        serial,
        timeout=15,
    )
    selinux_ctx = (selinux_out.strip().split()[0] if selinux_out.strip() else "") or "u:object_r:privapp_data_file:s0:c512,c768"

    backup_dir = WORKSPACE_DIR / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / "odlh-pre-purge-latest.db"

    with tempfile.TemporaryDirectory(prefix="odlh_purge_") as tmpdir:
        tmp_path = Path(tmpdir)
        local_db = tmp_path / "odlh-storage.db"
        adb(["shell", "rm -rf /sdcard/Download/odlh_purge_tmp && mkdir -p /sdcard/Download/odlh_purge_tmp"], serial)
        adb(
            [
                "shell",
                "su -c 'cp /data/data/com.google.android.gms/databases/odlh-storage.db* /sdcard/Download/odlh_purge_tmp/ && chmod -R 666 /sdcard/Download/odlh_purge_tmp'",
            ],
            serial,
            timeout=30,
        )
        code, _, err = adb(["pull", "/sdcard/Download/odlh_purge_tmp/.", str(tmp_path)], serial, timeout=60)
        adb(["shell", "rm -rf /sdcard/Download/odlh_purge_tmp"], serial)
        if code != 0 or not local_db.exists():
            raise RuntimeError(f"Failed to pull odlh-storage.db for rolling purge: {err.strip()}")

        conn = sqlite3.connect(local_db)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        before = conn.execute(
            "SELECT COUNT(*) FROM semantic_segment_table WHERE start_timestamp_seconds >= ?;",
            (cutoff_ts,),
        ).fetchone()[0]
        if before == 0:
            conn.close()
            print("[*] Rolling window already empty on Pixel 8a; skipping DB swap.")
            return cutoff_ts, 0, None, owner, selinux_ctx

        # Save verified checkpointed pre-purge backup for automatic rollback on import failure
        conn.close()
        backup_path.write_bytes(local_db.read_bytes())

        conn = sqlite3.connect(local_db)
        conn.execute(
            "DELETE FROM semantic_segment_table WHERE start_timestamp_seconds >= ?;",
            (cutoff_ts,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        conn.close()
        if integrity != "ok":
            raise RuntimeError(f"odlh-storage.db integrity check failed after purge: {integrity}")

        _install_odlh_db(serial, local_db, owner, selinux_ctx)

    print(f"[✓] Purged {before} rows from Pixel 8a odlh-storage.db (owner={owner}); rollback saved to {backup_path.name}.")
    return cutoff_ts, before, backup_path, owner, selinux_ctx


def main() -> int:
    parser = argparse.ArgumentParser(description="Import Pixel 10 cloud Timeline backup onto Pixel 8a.")
    parser.add_argument("--device", help="ADB serial")
    parser.add_argument("--source-device", default="Pixel 10", help="Backup device name to import from")
    parser.add_argument(
        "--refresh-days",
        type=int,
        default=30,
        help="Number of recent days to purge from Pixel 8a odlh-storage.db before importing (default: 30)",
    )
    args = parser.parse_args()

    serial = resolve_serial(args.device)
    print(f"[*] Triggering cloud Timeline backup import from '{args.source_device}' on {serial}")

    # 0. Purge rolling recent window via root (with automatic rollback if import fails)
    cutoff_ts, before_count, backup_path, owner, selinux_ctx = purge_recent_days_root(serial, args.refresh_days)

    def rollback_if_needed(reason: str) -> int:
        print(f"[!] {reason}")
        if backup_path and backup_path.exists():
            print(f"[*] Rolling back Pixel 8a odlh-storage.db from {backup_path.name}...")
            _install_odlh_db(serial, backup_path, owner, selinux_ctx)
            print("[✓] Rollback completed.")
        return 1

    # 1. Wake screen (assumes Pixel 8a is unlocked/no-PIN desk gateway)
    adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial)
    time.sleep(1)
    adb(["shell", "wm", "dismiss-keyguard"], serial)
    time.sleep(1)

    # 2. Warm-start Google Maps before launching Timeline (avoids WebView fallback after GMS restart)
    if args.refresh_days > 0 and before_count > 0:
        adb(["shell", "am", "start", "-n", "com.google.android.apps.maps/com.google.android.maps.MapsActivity"], serial)
        time.sleep(4)
    adb(
        [
            "shell",
            "am",
            "start",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            "https://www.google.com/maps/timeline",
            "com.google.android.apps.maps",
        ],
        serial,
    )
    wait_for_node(serial, timeout_s=20, desc_contains="Backup", clickable_only=True)

    # 3. Wait for and tap Backup cloud icon (unless Backup screen is already open)
    root = dismiss_interruptions(serial, dump_ui(serial))
    if root is None or not find_node(root, text_exact="Your backups"):
        backup_btn = wait_for_node(serial, timeout_s=30, desc_contains="Backup", clickable_only=True)
        if not backup_btn:
            return rollback_if_needed("Could not find Backup icon on Timeline screen.")
        tap_center(serial, backup_btn[1], "Backup icon")

    # 4. Wait for "Your backups" and source device row ("Pixel 10") — GMS cloud fetch can take 20-45s
    src_hit = wait_for_node(serial, timeout_s=60, text_exact=args.source_device)
    if not src_hit:
        return rollback_if_needed(f"Could not find '{args.source_device}' row on Backup screen.")

    _, (sx1, sy1, sx2, sy2) = src_hit
    row_cy = (sy1 + sy2) // 2
    root = dump_ui(serial)

    # Find overflow (3-dot) button on the same row (right of the text)
    overflow_bounds = None
    if root is not None:
        for node in root.iter("node"):
            b = parse_bounds(node.attrib.get("bounds", ""))
            if not b:
                continue
            if node.attrib.get("clickable") == "true" and b[0] >= sx2 - 20 and b[1] <= row_cy <= b[3]:
                overflow_bounds = b
                break
    if overflow_bounds:
        tap_center(serial, overflow_bounds, f"'{args.source_device}' overflow menu")
    else:
        # Fallback: standard right-edge overflow menu aligned vertically with the device row
        tap_center(serial, (940, sy1, 1040, sy2 + 40), f"'{args.source_device}' right-edge menu")

    # 5. Tap "Import" in menu
    imp_menu = wait_for_node(serial, timeout_s=10, text_exact="Import")
    if not imp_menu:
        return rollback_if_needed("Could not find 'Import' menu option.")
    tap_center(serial, imp_menu[1], "Import menu option")

    # 6. Confirm "Import" dialog
    time.sleep(1.5)
    root = dump_ui(serial)
    if root is not None:
        confirm = find_node(root, text_exact="Import", clickable_only=True) or find_node(
            root, text_exact="Continue", clickable_only=True
        )
        if confirm:
            tap_center(serial, confirm[1], "Import confirmation")

    # 7. Wait for import to complete (up to 180s)
    print("[*] Waiting for cloud backup import to finish...")
    time.sleep(5)
    deadline = time.time() + 180
    finished = False
    while time.time() < deadline:
        root = dump_ui(serial)
        if root is not None:
            if find_node(root, text_contains="Importing") or find_node(root, text_exact="Loading"):
                time.sleep(5)
                continue
            done_btn = find_node(root, text_exact="Done", clickable_only=True) or find_node(
                root, text_exact="OK", clickable_only=True
            )
            if done_btn:
                tap_center(serial, done_btn[1], "Done/OK")
            finished = True
            break
        time.sleep(5)

    if not finished:
        return rollback_if_needed("Timed out waiting for import completion.")

    # 8. Post-import verification: confirm rows were actually repopulated in odlh-storage.db
    if before_count > 0:
        after_count = _count_odlh_rows_since(serial, cutoff_ts)
        print(f"[*] Post-import verification: {after_count} rows >= cutoff (was {before_count} pre-purge)")
        if after_count <= 0:
            return rollback_if_needed(
                f"Post-import verification failed: 0 rows imported >= {cutoff_ts} (expected ~{before_count})."
            )

    print("[✓] Cloud backup import completed and verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

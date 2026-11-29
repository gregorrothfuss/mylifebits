#!/usr/bin/env python3
"""
Unified Multi-Source Enrichment Refresh for MyLifeBits.

Decoupled from Pixel 8 device sync. Refreshes all upstream enrichment sources into
`timeline_viewer.db`, regenerates evidence-backed `fix_proposals`, and enforces
DB integrity invariants:
  1. Photos Vault provenance (`is_partner`, `camera_model`, `provenance`) from `PHOTOS_VAULT_DB`
  2. Tiller transactions (from `--tiller-xlsx` temp export, auto-cleaned when `--delete-xlsx` is set)
  3. Regenerate `fix_proposals` (with cross-modal Tiller corroboration)
  4. Verify all DB integrity invariants (`scripts/audit_db_invariants.py`)
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from db import get_db_connection, init_db  # noqa: E402
from enrichment.layered_engine import LayeredTimelineEngine  # noqa: E402
from scripts.import_tiller_transactions import parse_tiller_xlsx  # noqa: E402

DEFAULT_VAULT_DB = Path(
    os.environ.get("PHOTOS_VAULT_DB", str(Path.home() / "projects" / "photos-vault" / "photos_vault.db"))
)


def sync_photos_vault_provenance(db_path: str, vault_db: Path) -> dict[str, int]:
    if not vault_db.exists():
        print(f"[!] Photos Vault DB not found at {vault_db}; skipping provenance sync.")
        return {"partner": 0, "verified_self": 0, "unclassified": 0}

    vconn = sqlite3.connect(f"file:{vault_db}?mode=ro", uri=True)
    vconn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in vconn.execute("PRAGMA table_info(media_items);").fetchall()}
        if not {"sha256", "is_partner", "owner", "provenance_source"}.issubset(cols):
            print("[!] Photos Vault media_items missing provenance columns; skipping.")
            return {"partner": 0, "verified_self": 0, "unclassified": 0}
        rows = vconn.execute(
            """
            SELECT sha256, is_partner, camera_make, camera_model, owner, provenance_source
            FROM media_items;
            """
        ).fetchall()
    finally:
        vconn.close()

    updates = []
    stats = {"partner": 0, "verified_self": 0, "unclassified": 0}
    for r in rows:
        is_p = int(r["is_partner"] or 0)
        owner = (r["owner"] or "").strip().lower()
        psrc = (r["provenance_source"] or "").strip()
        if is_p == 1 or (owner and owner not in ("unknown", "") and psrc and "partner" in psrc.lower()):
            is_p = 1
            prov = f"partner:{psrc or 'classified'}"
            stats["partner"] += 1
        elif is_p == 0 and owner and owner != "unknown" and psrc and psrc != "unclassified":
            prov = f"self:{psrc}"
            stats["verified_self"] += 1
        else:
            is_p = 0
            prov = None
            stats["unclassified"] += 1

        make = (r["camera_make"] or "").strip()
        model = (r["camera_model"] or "").strip()
        cam = model if (not make or model.lower().startswith(make.lower())) else f"{make} {model}"
        updates.append((is_p, cam or None, prov, r["sha256"]))

    conn = get_db_connection(db_path)
    try:
        conn.executemany(
            """
            UPDATE photos
            SET is_partner = ?,
                camera_model = COALESCE(?, camera_model),
                provenance = ?
            WHERE sha256 = ?;
            """,
            updates,
        )
        conn.commit()
    finally:
        conn.close()

    print(f"[✓] Photos Vault provenance synced: {stats}")
    return stats


def sync_tiller_from_xlsx(db_path: str, xlsx_path: Optional[Path], delete_after: bool = False) -> int:
    if not xlsx_path:
        print("[*] No --tiller-xlsx provided; keeping existing tiller_transactions.")
        return 0
    if not xlsx_path.exists():
        print(f"[!] Tiller XLSX not found: {xlsx_path}; skipping.")
        return 0

    rows = parse_tiller_xlsx(xlsx_path)
    conn = get_db_connection(db_path)
    try:
        conn.executemany(
            """
            INSERT INTO tiller_transactions (
                transaction_id, date, description, full_description, normalized_merchant,
                category, amount, account, institution
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(transaction_id) DO UPDATE SET
                date = excluded.date,
                description = excluded.description,
                full_description = excluded.full_description,
                normalized_merchant = excluded.normalized_merchant,
                category = excluded.category,
                amount = excluded.amount,
                account = excluded.account,
                institution = excluded.institution;
            """,
            rows,
        )
        conn.commit()
        min_d, max_d, cnt = conn.execute(
            "SELECT MIN(date), MAX(date), COUNT(*) FROM tiller_transactions;"
        ).fetchone()
        print(f"[✓] Tiller transactions upserted: {len(rows)} rows (DB total={cnt}, {min_d}..{max_d})")
    finally:
        conn.close()

    if delete_after:
        try:
            xlsx_path.unlink(missing_ok=True)
        except OSError:
            pass
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh all non-device MyLifeBits enrichment sources.")
    parser.add_argument("--db", default=str(REPO_ROOT / "timeline_viewer.db"))
    parser.add_argument("--vault-db", default=str(DEFAULT_VAULT_DB))
    parser.add_argument("--tiller-xlsx", default=None, help="Optional fresh Tiller export XLSX to ingest")
    parser.add_argument("--delete-xlsx", action="store_true", help="Delete --tiller-xlsx after ingesting")
    parser.add_argument("--skip-proposals", action="store_true", help="Skip fix_proposals regeneration")
    args = parser.parse_args()

    init_db(args.db)
    sync_photos_vault_provenance(args.db, Path(args.vault_db))
    sync_tiller_from_xlsx(
        args.db,
        Path(args.tiller_xlsx).resolve() if args.tiller_xlsx else None,
        delete_after=args.delete_xlsx,
    )

    if not args.skip_proposals:
        le = LayeredTimelineEngine(args.db)
        res = le.generate_evidence_backed_proposals(clear_pending=True)
        print(f"[✓] Proposals regenerated: {res}")

    audit = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "audit_db_invariants.py"), "--db", args.db],
        check=False,
    )
    return audit.returncode


if __name__ == "__main__":
    raise SystemExit(main())

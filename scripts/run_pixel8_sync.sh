#!/usr/bin/env bash
set -euo pipefail

WORKSPACE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${WORKSPACE_DIR}/.venv/bin/python"
IMPORT_SCRIPT="${WORKSPACE_DIR}/scripts/import_cloud_backup_pixel8.py"
SYNC_SCRIPT="${WORKSPACE_DIR}/scripts/sync_from_prod_via_pixel8.py"
LOG_DIR="${WORKSPACE_DIR}/logs"
mkdir -p "${LOG_DIR}"

echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] Starting Pixel 8 Cloud Import + Timeline Sync ==="
cd "${WORKSPACE_DIR}"

# 0. Create WAL-safe rolling online SQLite backup BEFORE any mutation
"${PYTHON_BIN}" -c "
import sqlite3, pathlib
src = sqlite3.connect('${WORKSPACE_DIR}/timeline_viewer.db', timeout=30.0)
bak_dir = pathlib.Path('${WORKSPACE_DIR}/backups')
bak_dir.mkdir(parents=True, exist_ok=True)
dst = sqlite3.connect(str(bak_dir / 'timeline_viewer_pre_sync_latest.db'))
src.backup(dst)
dst.close(); src.close()
print('[✓] Pre-sync online backup saved to backups/timeline_viewer_pre_sync_latest.db')
"

# 1. Trigger fresh Pixel 10 E2EE cloud backup import onto Pixel 8a
"${PYTHON_BIN}" "${IMPORT_SCRIPT}"

# 2. Pull updated GMS/Maps DBs from Pixel 8a and ingest into timeline_viewer.db
"${PYTHON_BIN}" "${SYNC_SCRIPT}"

# 2b. Sync canonical Citi Bike & Bay Wheels rides via Lyft API
"${PYTHON_BIN}" "${WORKSPACE_DIR}/scripts/sync_citibike.py"

# 3. Verify ODLH <-> timeline_viewer.db parity and zero silent corruption
LATEST_P10_JSON=$(ls -1 "${WORKSPACE_DIR}"/pixel10_export/Timeline-2*.json 2>/dev/null | sort | tail -n 1 || true)
if [[ -n "${LATEST_P10_JSON}" ]]; then
    "${PYTHON_BIN}" "${WORKSPACE_DIR}/scripts/verify_sync_integrity.py" --json "${LATEST_P10_JSON}"
else
    "${PYTHON_BIN}" "${WORKSPACE_DIR}/scripts/verify_sync_integrity.py"
fi

# 4. Run structural DB integrity invariants (Place ID hijacks, L0 overlaps, PXL UTC drift, child visits)
"${PYTHON_BIN}" "${WORKSPACE_DIR}/scripts/audit_db_invariants.py"

echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] Pixel 8 Cloud Import + Timeline Sync Completed ==="

#!/usr/bin/env python3
"""
Ingests Tiller Foundation Template `Transactions` tab from an exported `.xlsx` workbook
into `tiller_transactions` in `timeline_viewer.db` for cross-modal timeline corroboration.

Zero external dependencies (uses stdlib `zipfile` + `xml.etree.ElementTree`).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from db import get_db_connection, init_db  # noqa: E402

_PROCESSOR_PREFIX_RE = re.compile(
    r"^(?:sq\s*\*|tst\s*\*|sp\s+|pp\s*\*|py\s*\*|dd\s*\*|toast\s*\*|"
    r"aplpay\s+|apple\s+pay\s+|goog\s*\*|google\s*\*|ck\s*\*|bt\s*\*|"
    r"pos\s+debit\s+|debit\s+card\s+purchase\s+|purchase\s+authorized\s+on\s+\d{2}/\d{2}\s+)",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_COL_LETTERS_RE = re.compile(r"^([A-Z]+)")


def _col_index(cell_ref: str) -> int:
    m = _COL_LETTERS_RE.match(cell_ref or "")
    if not m:
        return -1
    idx = 0
    for ch in m.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _excel_serial_to_date(val: str) -> Optional[str]:
    if not val:
        return None
    s = str(val).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", s)
    if m:
        mo, dy, yr = map(int, m.groups())
        if yr < 100:
            yr += 2000
        try:
            return datetime.date(yr, mo, dy).isoformat()
        except ValueError:
            return None
    try:
        serial = float(s)
        if 25000 <= serial <= 80000:
            base = datetime.date(1899, 12, 30)
            return (base + datetime.timedelta(days=int(round(serial)))).isoformat()
    except ValueError:
        pass
    return None


def normalize_merchant(desc: str, full_desc: str = "") -> str:
    raw = (desc or full_desc or "").strip().lower()
    raw = _PROCESSOR_PREFIX_RE.sub("", raw)
    raw = _NON_ALNUM_RE.sub(" ", raw)
    return " ".join(raw.split())


def parse_tiller_xlsx(xlsx_path: Path) -> List[Tuple[str, str, str, str, str, str, Optional[float], str, str]]:
    with zipfile.ZipFile(xlsx_path) as zf:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        ns = {
            "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        }
        rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_map = {el.attrib["Id"]: el.attrib["Target"] for el in rels}
        sheets = [
            (s.attrib["name"], rel_map[s.attrib["{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"]])
            for s in wb.findall(".//m:sheet", ns)
        ]
        tx_target = next((t for n, t in sheets if n.strip().lower() == "transactions"), sheets[0][1])
        if not tx_target.startswith("xl/"):
            tx_target = "xl/" + tx_target.lstrip("/")

        sst: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            for _, el in ET.iterparse(zf.open("xl/sharedStrings.xml"), events=("end",)):
                if el.tag.endswith("}si"):
                    sst.append("".join(t.text or "" for t in el.iter() if t.tag.endswith("}t")))
                    el.clear()

        header_map: Dict[str, int] = {}
        rows_out: List[Tuple[str, str, str, str, str, str, Optional[float], str, str]] = []
        row_num = 0
        for _, el in ET.iterparse(zf.open(tx_target), events=("end",)):
            if not el.tag.endswith("}row"):
                continue
            row_num += 1
            cells: Dict[int, str] = {}
            for c in el:
                ci = _col_index(c.attrib.get("r", ""))
                if ci < 0:
                    continue
                t = c.attrib.get("t")
                v = c.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v")
                if v is None:
                    is_el = c.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}is")
                    val = "".join(x.text or "" for x in is_el.iter() if x.tag.endswith("}t")) if is_el is not None else ""
                elif t == "s":
                    val = sst[int(v.text)] if v.text and int(v.text) < len(sst) else ""
                else:
                    val = v.text or ""
                cells[ci] = val
            el.clear()

            if row_num == 1:
                for ci, name in cells.items():
                    key = name.strip().lower()
                    if key:
                        header_map[key] = ci
                continue

            def _get(col: str) -> str:
                idx = header_map.get(col)
                return cells.get(idx, "").strip() if idx is not None else ""

            date_str = _excel_serial_to_date(_get("date"))
            if not date_str:
                continue
            desc = _get("description")
            full_desc = _get("full description")
            if not desc and not full_desc:
                continue
            cat = _get("category")
            amt_raw = _get("amount").replace("$", "").replace(",", "")
            try:
                amt: Optional[float] = round(float(amt_raw), 2) if amt_raw else None
            except ValueError:
                amt = None
            acct = _get("account")
            inst = _get("institution")
            tx_id = _get("transaction id")
            if not tx_id:
                tx_id = hashlib.sha256(f"{date_str}|{desc}|{amt}|{acct}".encode("utf-8")).hexdigest()[:24]
            norm = normalize_merchant(desc, full_desc)
            rows_out.append((tx_id, date_str, desc, full_desc, norm, cat, amt, acct, inst))

    return rows_out


def main() -> int:
    parser = argparse.ArgumentParser(description="Import Tiller Transactions XLSX into timeline_viewer.db")
    parser.add_argument("--xlsx", default=str(REPO_ROOT / "data" / "tiller" / "tiller.xlsx"))
    parser.add_argument("--db", default=str(REPO_ROOT / "timeline_viewer.db"))
    args = parser.parse_args()

    xlsx_path = Path(args.xlsx).resolve()
    if not xlsx_path.exists():
        print(f"[FAIL] XLSX not found: {xlsx_path}")
        return 1

    init_db(args.db)
    rows = parse_tiller_xlsx(xlsx_path)
    conn = get_db_connection(args.db)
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
        print(f"[✓] Imported {len(rows)} Tiller transactions -> DB total={cnt} ({min_d} .. {max_d})")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
Excel reading utilities using openpyxl.
"""

import openpyxl
from typing import Optional, List, Dict, Tuple


def _read_rows(ws, headers: List[str], start_row: int) -> List[Dict]:
    """Read data rows using iter_rows for fast bulk access."""
    rows = []
    for row_cells in ws.iter_rows(
        min_row=start_row, max_row=ws.max_row,
        min_col=1, max_col=len(headers),
        values_only=True
    ):
        row_data = {}
        has_data = False
        for idx, val in enumerate(row_cells):
            header = headers[idx]
            # Strip string values; drop empty-strings so blank cells
            # (including whitespace-only ones) don't look like real data.
            if isinstance(val, str):
                val = val.strip()
                if not val:
                    continue
            if val is not None:
                row_data[header] = val
                has_data = True
        if has_data:
            rows.append(row_data)
    return rows


def _peek_headers(ws, row_num: int) -> List[str]:
    """Read a row from *ws* and return cleaned-up header strings."""
    headers: List[str] = []
    for row_cells in ws.iter_rows(
        min_row=row_num, max_row=row_num, values_only=True
    ):
        for val in row_cells:
            h = str(val).strip() if val else f"col_{len(headers)+1}"
            if h and len(h) >= 2:
                if (h[0] == "'" and h[-1] == "'") or (h[0] == '"' and h[-1] == '"'):
                    h = h[1:-1]
            headers.append(h)
    return headers


def _looks_like_data_row(headers: List[str]) -> bool:
    """Return True when *headers* looks like data rather than column names.

    Heuristic: a row containing a bare number (integer or float) or an
    empty string is almost certainly a data row, not a header row.
    """
    for h in headers:
        stripped = h.strip("'\"")
        if not stripped:
            return True             # blank cell → data
        try:
            float(stripped)
            return True             # numeric cell → data
        except ValueError:
            pass
    return False


def _detect_header_row(ws, preferred: int) -> Tuple[int, int]:
    """Return ``(header_row, data_start_row)``, falling back to row 1
    when *preferred* doesn't look like column headers."""
    headers = _peek_headers(ws, preferred)
    if _looks_like_data_row(headers):
        return 1, 2
    return preferred, preferred + 1


def read_excel_rows(
    file_path: str,
    sheet_name: Optional[str] = None,
    header_row: int = 2,
    data_start_row: int = 3,
) -> List[Dict]:
    """
    Read an Excel file and return rows as list of dicts.

    Auto-detects header placement: if *header_row* looks like data
    (contains numbers or blanks) the reader falls back to row 1.
    """
    wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
    if sheet_name:
        ws = wb[sheet_name]
    else:
        ws = wb.active

    header_row, data_start_row = _detect_header_row(ws, header_row)
    headers = _peek_headers(ws, header_row)
    rows = _read_rows(ws, headers, data_start_row)
    wb.close()
    return rows


def read_sheet_rows(
    file_path: str,
    sheet_name: str = None,
    header_row: int = 1,
    data_start_row: int = 2,
) -> List[Dict]:
    """
    Read a specific sheet with header-on-row-1 layout.
    Missing named sheets are explicit errors; unnamed reads use the first sheet.
    """
    wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
    try:
        if sheet_name and sheet_name not in wb.sheetnames:
            raise ValueError('缺少工作表：' + sheet_name)
        ws = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]
        header_row, data_start_row = _detect_header_row(ws, header_row)
        headers = _peek_headers(ws, header_row)
        return _read_rows(ws, headers, data_start_row)
    finally:
        wb.close()


def read_sheet_data(file_path, sheet_name):
    """Strict ledger headers plus physical Excel row numbers, without sheet fallback."""
    wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
    try:
        if sheet_name not in wb.sheetnames:
            raise ValueError('缺少工作表：' + sheet_name)
        ws = wb[sheet_name]
        headers = _peek_headers(ws, 1)
        rows = []
        for number, cells in enumerate(ws.iter_rows(min_row=2, values_only=True), 2):
            if not any(v is not None and (not isinstance(v,str) or v.strip()) for v in cells):
                continue
            row = dict(zip(headers,cells))
            row['_excel_row'] = number
            rows.append(row)
        return headers, rows
    finally:
        wb.close()

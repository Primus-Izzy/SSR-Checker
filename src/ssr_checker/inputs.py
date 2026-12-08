"""Read URLs from uploaded files (TXT, CSV, JSON, XLSX) or pasted text."""

from __future__ import annotations

import csv
import io
import itertools
import json
import zipfile
from pathlib import Path
from typing import Iterable, List, Optional

URL_COLUMN_NAMES = ("url", "urls", "website", "link", "domain", "site", "address")
SUPPORTED_EXTENSIONS = (".txt", ".csv", ".json", ".xlsx")
MAX_ROWS = 50_000  # rows or lines read from one input; the caller usually passes a lower limit
MAX_XLSX_UNCOMPRESSED = 50 * 1024 * 1024  # an .xlsx is a zip file: refuse ones that expand to more


class InputError(ValueError):
    """The file cannot be read as a list of URLs."""


def _capped(rows: Iterable, max_rows: int, header: int = 0) -> List:
    """The rows as a list, or InputError if there are more than ``max_rows`` (plus ``header`` rows)."""
    taken = list(itertools.islice(rows, max_rows + header + 1))
    if len(taken) > max_rows + header:
        raise InputError(f"The input has more than {max_rows} lines or rows.")
    return taken


def parse_text(text: str, max_lines: int = MAX_ROWS) -> List[str]:
    """One URL per line; blank lines and lines starting with # are ignored."""
    lines = (line.strip() for line in io.StringIO(text, newline=None))  # \n, \r\n and \r
    return _capped((line for line in lines if line and not line.startswith("#")), max_lines)


def _pick_column(headers: List[str], wanted: Optional[str]) -> int:
    lowered = [str(h).strip().lower() for h in headers]
    if wanted:
        if wanted.strip().lower() not in lowered:
            raise InputError(f"Column '{wanted}' not found. Columns in the file: {', '.join(map(str, headers))}.")
        return lowered.index(wanted.strip().lower())
    for name in URL_COLUMN_NAMES:
        if name in lowered:
            return lowered.index(name)
    return 0


def _from_rows(rows: List[List[object]], url_column: Optional[str]) -> List[str]:
    if not rows:
        return []
    headers = [str(c) if c is not None else "" for c in rows[0]]
    looks_like_header = any(h.strip().lower() in URL_COLUMN_NAMES for h in headers) or bool(url_column)
    if looks_like_header:
        index = _pick_column(headers, url_column)
        body = rows[1:]
    else:
        index, body = 0, rows  # no header row: first column holds the URLs
    return [str(r[index]).strip() for r in body if len(r) > index and r[index] not in (None, "")]


def read_urls(filename: str, data: bytes, url_column: Optional[str] = None, max_rows: int = MAX_ROWS) -> List[str]:
    """Return the raw URL strings in an uploaded file (at most ``max_rows`` rows are read)."""
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise InputError(f"Unsupported file type '{suffix or filename}'. Use {', '.join(SUPPORTED_EXTENSIONS)}.")
    try:
        if suffix == ".txt":
            return parse_text(data.decode("utf-8-sig"), max_rows)
        if suffix == ".csv":
            text = data.decode("utf-8-sig")
            rows = _capped(csv.reader(io.StringIO(text)), max_rows, header=1)
            return _from_rows(rows, url_column)
        if suffix == ".json":
            payload = json.loads(data.decode("utf-8-sig"))
            if isinstance(payload, dict):
                payload = payload.get("urls") or payload.get("websites") or []
            if not isinstance(payload, list):
                raise InputError("The JSON file must be a list of URLs or an object with a 'urls' list.")
            payload = _capped(payload, max_rows)
            urls = []
            for item in payload:
                if isinstance(item, str):
                    urls.append(item)
                elif isinstance(item, dict):
                    key = url_column if url_column in item else next((k for k in URL_COLUMN_NAMES if k in item), None)
                    if key:
                        urls.append(str(item[key]))
            return urls
        from openpyxl import load_workbook

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(member.file_size for member in archive.infolist()) > MAX_XLSX_UNCOMPRESSED:
                raise InputError("The spreadsheet expands to more than 50 MB. Save the URLs as CSV or TXT instead.")
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            sheet = workbook.active
            rows = [list(row) for row in _capped(sheet.iter_rows(values_only=True), max_rows, header=1)]
        finally:
            workbook.close()
        return _from_rows(rows, url_column)
    except InputError:
        raise
    except Exception as exc:
        raise InputError(f"Could not read {filename}: {exc}") from exc

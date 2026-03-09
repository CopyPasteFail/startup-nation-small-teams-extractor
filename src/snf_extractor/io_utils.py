from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, Iterable, List, Optional

RESULT_COLUMNS = [
    "company_name",
    "company_url",
    "company_website",
    "role",
    "role_order",
    "person_name",
    "person_profile_url",
    "linkedin_url",
    "is_selected_target",
    "status",
    "notes",
]

DEFAULT_NAME_CANDIDATES = ["Name", "Company Name", "company_name", "company"]
DEFAULT_URL_CANDIDATES = ["Finder URL", "Company URL", "company_url", "url"]


def read_input_rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return [dict(row) for row in reader]


def resolve_column(requested: Optional[str], available: Iterable[str], candidates: List[str]) -> str:
    available_list = list(available)
    if requested:
        if requested in available_list:
            return requested
        raise ValueError(f"Requested column '{requested}' not found. Available: {available_list}")
    for candidate in candidates:
        if candidate in available_list:
            return candidate
    raise ValueError(f"Could not auto-detect column from candidates {candidates}. Available: {available_list}")


def row_key(company_url: str, company_name: str) -> str:
    return f"{company_url.strip().lower()}||{company_name.strip().lower()}"


def load_existing_results(path: Path) -> Dict[str, Dict[str, str]]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        out: Dict[str, Dict[str, str]] = {}
        for row in reader:
            key = row_key(row.get("company_url", ""), row.get("company_name", ""))
            out[key] = row
        return out


def write_results_atomic(path: Path, rows: List[Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=RESULT_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in RESULT_COLUMNS})
    tmp_path.replace(path)

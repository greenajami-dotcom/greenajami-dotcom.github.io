"""Shared helpers for reading/writing leads.csv (atomic writes)."""
import csv
from pathlib import Path

LEADS_FILE = Path(__file__).parent / "leads.csv"
FIELDS = ["company_name", "website", "email", "status", "last_contacted", "notes"]


def read_leads() -> list:
    if not LEADS_FILE.exists():
        return []
    with LEADS_FILE.open(newline="", encoding="utf-8-sig") as f:
        return [{k: (row.get(k) or "") for k in FIELDS} for row in csv.DictReader(f)]


def write_leads(rows: list) -> None:
    tmp = LEADS_FILE.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(LEADS_FILE)

from __future__ import annotations

import argparse
import csv
from collections import Counter
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate and summarize scraper output CSV")
    parser.add_argument("--results", default="output/results.csv", help="Path to results CSV")
    args = parser.parse_args()

    path = Path(args.results)
    if not path.exists():
        raise FileNotFoundError(f"Results CSV not found: {path}")

    with path.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    total = len(rows)
    statuses = Counter((row.get("status") or "").strip() for row in rows)
    linkedin_count = sum(1 for row in rows if (row.get("linkedin_url") or "").strip())

    print(f"results_file: {path}")
    print(f"total_rows: {total}")
    print(f"linkedin_found: {linkedin_count}")
    print("status_breakdown:")
    for status, count in sorted(statuses.items()):
        print(f"  {status or '<blank>'}: {count}")

    print("\nfirst_10_failures:")
    failures = [r for r in rows if (r.get("status") or "") not in {"success"}]
    for row in failures[:10]:
        print(
            f"- {row.get('company_name', '')} | {row.get('status', '')} | "
            f"role={row.get('selected_role', '')} | notes={row.get('notes', '')}"
        )


if __name__ == "__main__":
    main()

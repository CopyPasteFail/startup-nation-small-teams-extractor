# Startup Nation Finder Leadership LinkedIn Extractor

Local Python + Playwright tool for conservative extraction of leadership LinkedIn URLs from Startup Nation Finder company pages.

## What it does

For each company row in your input CSV:
1. Opens the Finder company page.
2. Navigates to Team (click Team when available, otherwise uses `?section=team`).
3. Looks for exact visible role `CTO`.
4. If no exact `CTO`, looks for exact visible role `CEO`.
5. Opens the selected person profile and extracts visible LinkedIn URL (if present).
6. Writes output CSV row with status and notes.

## Status values

- `success`: target found and visible LinkedIn extracted.
- `no_target_found`: no exact visible `CTO` or `CEO` found.
- `no_linkedin_visible`: target profile opened but no visible LinkedIn URL found.
- `page_error`: load/select/open failure or malformed row.
- `ambiguous_match`: multiple exact matches for chosen role; best candidate selected conservatively.

## Input CSV schema

Required logical fields:
- company name column (auto-detect defaults include `Name`)
- company URL column (auto-detect defaults include `Finder URL`)

Detected from your CSV:
- company name: `Name`
- company URL: `Finder URL`

Current CSV headers found:
- `Name`
- `Finder URL`
- `Description`
- `Primary Sector`
- `Founded`
- `Employees`
- `Funding Stage`

## Output CSV schema

Output columns:
- `company_name`
- `company_url`
- `selected_role`
- `person_name`
- `person_profile_url`
- `linkedin_url`
- `status`
- `notes`

## Resume and retry behavior

- Output file is checkpointed after each processed row.
- Re-running with resume enabled skips rows already in output unless their status is in `--retry-statuses`.
- Default retry statuses: `page_error,ambiguous_match`.

Example retry only failed pages:
```powershell
snf-extract --input-csv "D:\OneDrive\Desktop\Companies List 2026-03-09 1773054293167.csv" --retry-statuses "page_error,ambiguous_match"
```

## Authentication (safe local options)

The tool does not automate LinkedIn actions. It only reads visible data from Finder pages you can access.

Use one of these approaches:

1. Persistent browser profile (recommended when already signed in)
- Pass your Chromium/Chrome user data dir to reuse existing login state.
- Example:
```powershell
snf-extract --input-csv "D:\OneDrive\Desktop\Companies List 2026-03-09 1773054293167.csv" --user-data-dir "C:\Users\<you>\AppData\Local\Google\Chrome\User Data" --channel chrome
```
- Close regular Chrome before running to avoid profile lock issues.

2. Playwright storage state JSON
- Create/login once in a separate flow, then reuse `--storage-state path.json`.

## Windows setup

From project directory:

```powershell
cd "C:\Users\omerb\Documents\New project"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
pip install -e .
```

## Run commands

Basic run (uses auto-detected columns):

```powershell
snf-extract --input-csv "D:\OneDrive\Desktop\Companies List 2026-03-09 1773054293167.csv"
```

Run with explicit columns and visible browser:

```powershell
snf-extract --input-csv "D:\OneDrive\Desktop\Companies List 2026-03-09 1773054293167.csv" --company-name-column "Name" --company-url-column "Finder URL" --channel chrome
```

Run headless:

```powershell
snf-extract --input-csv "D:\OneDrive\Desktop\Companies List 2026-03-09 1773054293167.csv" --headless
```

Custom output/log and retry policy:

```powershell
snf-extract --input-csv "D:\OneDrive\Desktop\Companies List 2026-03-09 1773054293167.csv" --output-csv "output\results.csv" --log-dir "logs" --retry-statuses "page_error,ambiguous_match,no_linkedin_visible"
```

## Validation command

```powershell
python scripts\validate_results.py --results output\results.csv
```

## Pre-push checks

This repo uses a native git pre-push hook that runs `ruff`, `pyright`, and `detect-secrets`.

Set up the hook path once in this clone:

```powershell
git config core.hooksPath .githooks
```

Install the Python tooling into your environment:

```powershell
pip install -r requirements.txt
```

`detect-secrets` installs a `detect-secrets-hook` command into the same Python environment, so no separate binary install is needed.

The hook uses `.secrets.baseline` to ignore approved findings. If you add or update secrets scanning rules, regenerate that baseline.

This prints row counts, status breakdown, LinkedIn coverage, and first failed rows.

## Project structure

```text
.
├─ config/
│  └─ sample_config.json
├─ .githooks/
│  └─ pre-push
├─ .secrets.baseline
├─ logs/
├─ output/
├─ scripts/
│  └─ validate_results.py
├─ src/
│  └─ snf_extractor/
│     ├─ __init__.py
│     ├─ cli.py
│     ├─ io_utils.py
│     └─ scraper.py
├─ pyrightconfig.json
├─ pyproject.toml
└─ requirements.txt
```

## Notes on conservatism

- Role matching is strict to exact visible `CTO` first, then exact visible `CEO`.
- If multiple exact matches exist, the tool chooses the best available match and marks ambiguity.
- If a LinkedIn URL is not visible on the selected profile page, it leaves `linkedin_url` blank and marks accordingly.

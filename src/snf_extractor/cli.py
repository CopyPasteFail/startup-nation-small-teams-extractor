from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Set

from playwright.sync_api import sync_playwright

from snf_extractor.io_utils import (
    DEFAULT_NAME_CANDIDATES,
    DEFAULT_URL_CANDIDATES,
    read_input_rows,
    resolve_column,
)
from snf_extractor.phased_pipeline import run_selected_phases
from snf_extractor.scraper import TARGET_STATUSES, create_context, wait_for_manual_login

MIN_DELAY_MS = 1200
MIN_JITTER_MS = 400


def _setup_logger(log_dir: Path, verbose: bool) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = log_dir / f"run_{stamp}.log"

    logger = logging.getLogger("snf_extractor")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    ch = logging.StreamHandler()
    ch.setLevel(logging.DEBUG if verbose else logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    logger.info("Log file: %s", log_path)
    return logger


def _parse_csv_list(value: str) -> Set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Startup Nation Finder leadership LinkedIn extractor")
    parser.add_argument("--input-csv", required=True, help="Path to input CSV")
    parser.add_argument("--output-csv", default="output/results.csv", help="Path to output CSV")
    parser.add_argument("--config", help="Optional JSON config file (CLI args override file values)")

    parser.add_argument("--phase", choices=["all", "phase1", "phase2", "phase3", "phase4"], default="all", help="Which phase to run")

    parser.add_argument("--company-name-column", help="Input CSV column for company name")
    parser.add_argument("--company-url-column", help="Input CSV column for Finder company URL")

    parser.add_argument("--resume", action="store_true", default=True, help="Resume from existing outputs")
    parser.add_argument("--no-resume", action="store_true", help="Ignore existing output/intermediate files")
    parser.add_argument(
        "--retry-statuses",
        default="page_error,ambiguous_match",
        help="Comma-separated statuses eligible for retry when resuming",
    )

    parser.add_argument("--headless", action="store_true", help="Run headless browser")
    parser.add_argument("--timeout-ms", type=int, default=45000, help="Playwright timeout per operation")
    parser.add_argument("--delay-ms", type=int, default=5000, help="Base delay between requests")
    parser.add_argument("--jitter-ms", type=int, default=2000, help="Random extra delay range (0..jitter_ms)")
    parser.add_argument("--hard-request-cap", type=int, default=150, help="Hard max number of network page requests per run")
    parser.add_argument("--max-consecutive-rate-limits", type=int, default=2, help="Stop run after this many consecutive 429-limited rows")

    parser.add_argument("--storage-state", help="Path to Playwright storage state JSON")
    parser.add_argument("--user-data-dir", help="Path to browser user data directory for persistent context")
    parser.add_argument("--channel", default="chrome", help="Browser channel (chrome, msedge, chromium)")

    parser.add_argument("--manual-login", action="store_true", help="Open Finder and wait for manual login before extraction")
    parser.add_argument("--manual-login-url", default="https://finder.startupnationcentral.org/", help="URL to open during manual login wait")
    parser.add_argument("--manual-login-timeout-seconds", type=int, default=60, help="Max seconds to wait for manual login completion")

    parser.add_argument("--log-dir", default="logs", help="Directory for run logs")
    parser.add_argument("--verbose", action="store_true", help="Verbose console logs")

    return parser


def _parse_cli_provided_keys(argv: List[str]) -> Set[str]:
    provided: Set[str] = set()
    for token in argv:
        if not token.startswith("--"):
            continue
        key = token[2:].split("=", 1)[0].replace("-", "_")
        if key:
            provided.add(key)
    return provided


def _merge_config(args: argparse.Namespace, cli_provided_keys: Set[str]) -> argparse.Namespace:
    if not args.config:
        return args

    config_path = Path(args.config)
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    for key, value in payload.items():
        if not hasattr(args, key):
            continue
        if key in cli_provided_keys:
            continue
        setattr(args, key, value)
    return args


def _validate_statuses(retry_statuses: Set[str]) -> None:
    unknown = retry_statuses - TARGET_STATUSES
    if unknown:
        raise ValueError(f"Unknown retry statuses: {sorted(unknown)}. Supported: {sorted(TARGET_STATUSES)}")


def main() -> None:
    parser = build_parser()
    cli_provided_keys = _parse_cli_provided_keys(sys.argv[1:])
    args = parser.parse_args()
    args = _merge_config(args, cli_provided_keys=cli_provided_keys)

    if args.no_resume:
        args.resume = False

    retry_statuses = _parse_csv_list(args.retry_statuses)
    _validate_statuses(retry_statuses)

    input_csv = Path(args.input_csv)
    output_csv = Path(args.output_csv)
    output_dir = output_csv.parent

    logger = _setup_logger(Path(args.log_dir), verbose=args.verbose)
    logger.info("Input CSV: %s", input_csv)
    logger.info("Output CSV: %s", output_csv)
    logger.info("Phase: %s", args.phase)

    if args.headless:
        logger.warning("Finder extraction requires an open browser for manual security clearance. Forcing headed mode.")
        args.headless = False

    if args.delay_ms < MIN_DELAY_MS:
        logger.warning(
            "Delay %dms is too aggressive for Finder. Raising to safe minimum %dms.",
            args.delay_ms,
            MIN_DELAY_MS,
        )
        args.delay_ms = MIN_DELAY_MS

    if args.jitter_ms < MIN_JITTER_MS:
        logger.warning(
            "Jitter %dms is too low for Finder. Raising to safe minimum %dms.",
            args.jitter_ms,
            MIN_JITTER_MS,
        )
        args.jitter_ms = MIN_JITTER_MS

    logger.info("Rate settings: delay_ms=%d jitter_ms=%d hard_request_cap=%d", args.delay_ms, args.jitter_ms, args.hard_request_cap)

    rows = read_input_rows(input_csv)
    if not rows:
        raise ValueError("Input CSV is empty.")

    available_columns = rows[0].keys()
    name_col = resolve_column(args.company_name_column, available_columns, DEFAULT_NAME_CANDIDATES)
    url_col = resolve_column(args.company_url_column, available_columns, DEFAULT_URL_CANDIDATES)
    logger.info("Using columns -> company_name: '%s', company_url: '%s'", name_col, url_col)

    with sync_playwright() as playwright:
        context, _ = create_context(
            playwright=playwright,
            headless=args.headless,
            timeout_ms=args.timeout_ms,
            storage_state=args.storage_state,
            user_data_dir=args.user_data_dir,
            channel=args.channel,
        )

        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.manual_login:
                wait_for_manual_login(
                    page=page,
                    login_url=args.manual_login_url,
                    timeout_seconds=args.manual_login_timeout_seconds,
                    logger=logger,
                )

            run_selected_phases(
                context=context,
                phase=args.phase,
                input_rows=rows,
                name_col=name_col,
                url_col=url_col,
                output_csv=output_csv,
                output_dir=output_dir,
                resume=args.resume,
                retry_statuses=retry_statuses,
                delay_ms=args.delay_ms,
                jitter_ms=args.jitter_ms,
                max_consecutive_rate_limits=args.max_consecutive_rate_limits,
                hard_request_cap=args.hard_request_cap,
                logger=logger,
            )
        finally:
            context.close()


if __name__ == "__main__":
    main()


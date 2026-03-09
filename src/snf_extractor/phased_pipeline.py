from __future__ import annotations

import csv
import html
import json
import logging
import random
import re
from pathlib import Path
from typing import Dict, List, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from playwright.sync_api import BrowserContext, TimeoutError as PlaywrightTimeoutError

from .io_utils import write_results_atomic
from .scraper import (
    Candidate,
    _extract_company_website,
    _extract_profile_name,
    _extract_team_candidates,
    _extract_visible_linkedin_url,
    _is_challenge_page,
    _is_rate_limited_page,
    _with_team_query,
    wait_for_security_challenge,
)

PHASE1_COLUMNS = ["company_name", "company_url", "team_url", "team_html_path", "status", "notes"]
PHASE2_COLUMNS = [
    "company_name",
    "company_url",
    "company_website",
    "team_members_json",
    "founder_names",
    "founder_profile_urls",
    "founder_linkedin_urls",
    "cofounder_names",
    "cofounder_profile_urls",
    "cofounder_linkedin_urls",
    "ceo_names",
    "ceo_profile_urls",
    "ceo_linkedin_urls",
    "cto_names",
    "cto_profile_urls",
    "cto_linkedin_urls",
    "selected_role",
    "person_name",
    "person_profile_url",
    "status",
    "notes",
]
PHASE3_COLUMNS = [
    "company_name",
    "company_url",
    "person_profile_url",
    "profile_html_path",
    "profile_html_paths_json",
    "status",
    "notes",
]
PHASE4_COLUMNS = [
    "company_name",
    "company_url",
    "person_profile_url",
    "person_name",
    "linkedin_url",
    "team_members_json",
    "founder_linkedin_urls",
    "cofounder_linkedin_urls",
    "ceo_linkedin_urls",
    "cto_linkedin_urls",
    "status",
    "notes",
]

PHASE1_FILE = "phase1_team_fetch.csv"
PHASE2_FILE = "phase2_targets.csv"
PHASE3_FILE = "phase3_profile_fetch.csv"
PHASE4_FILE = "phase4_linkedin_extract.csv"


def _safe_slug(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", value or "").strip("-").lower()
    return cleaned or fallback


def _key(company_name: str, company_url: str) -> str:
    return f"{company_name.strip().lower()}||{company_url.strip().lower()}"


def _phase_paths(output_dir: Path) -> Dict[str, Path]:
    return {
        "phase1": output_dir / PHASE1_FILE,
        "phase2": output_dir / PHASE2_FILE,
        "phase3": output_dir / PHASE3_FILE,
        "phase4": output_dir / PHASE4_FILE,
    }


def _normalize_cache_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    return urlunparse((scheme, netloc, path, "", query, ""))


def _extract_cached_canonical_url(html_path: Path) -> str:
    try:
        text = html_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""

    patterns = [
        r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)["\']',
        r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']canonical["\']',
        r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:url["\']',
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return _normalize_cache_url(html.unescape(match.group(1)))
    return ""


def _build_html_cache_index(cache_dir: Path) -> Dict[str, Path]:
    index: Dict[str, Path] = {}
    if not cache_dir.exists():
        return index

    for html_path in sorted(cache_dir.glob("*.html")):
        canonical_url = _extract_cached_canonical_url(html_path)
        if canonical_url and html_path.exists():
            index.setdefault(canonical_url, html_path)
    return index


def _augment_profile_cache_index_from_phase3(cache_index: Dict[str, Path], phase3_csv: Path) -> Dict[str, Path]:
    if not phase3_csv.exists():
        return cache_index

    with phase3_csv.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            for raw_url, raw_path in _json_loads_map(row.get("profile_html_paths_json", "")).items():
                html_path = Path(raw_path)
                if html_path.exists():
                    cache_index.setdefault(raw_url, html_path)

            profile_url = _normalize_cache_url(row.get("person_profile_url", ""))
            profile_html_path = Path((row.get("profile_html_path", "") or "").strip()) if (row.get("profile_html_path", "") or "").strip() else None
            if profile_url and profile_html_path and profile_html_path.exists():
                cache_index.setdefault(profile_url, profile_html_path)

    return cache_index


def _csv_values(value: str) -> List[str]:
    return [item.strip() for item in (value or "").split(";") if item.strip()]


def _join_values(values: List[str]) -> str:
    return "; ".join([value for value in values if value])


def _parse_role_people(names_raw: str, profile_urls_raw: str, linkedin_urls_raw: str) -> List[Dict[str, str]]:
    names = _csv_values(names_raw)
    profile_urls = _csv_values(profile_urls_raw)
    linkedin_urls = _csv_values(linkedin_urls_raw)
    count = max(len(names), len(profile_urls), len(linkedin_urls))
    people: List[Dict[str, str]] = []
    for idx in range(count):
        people.append(
            {
                "person_name": names[idx] if idx < len(names) else "",
                "person_profile_url": profile_urls[idx] if idx < len(profile_urls) else "",
                "linkedin_url": linkedin_urls[idx] if idx < len(linkedin_urls) else "",
                "role_order": str(idx + 1),
            }
        )
    return [person for person in people if person["person_name"] or person["person_profile_url"] or person["linkedin_url"]]


def _serialize_team_members(items: List[Dict[str, str]]) -> str:
    if not items:
        return ""
    return json.dumps(items, ensure_ascii=True)


def _deserialize_team_members(raw: str) -> List[Dict[str, str]]:
    if not (raw or "").strip():
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []

    members: List[Dict[str, str]] = []
    for idx, item in enumerate(payload, start=1):
        if not isinstance(item, dict):
            continue
        role = (item.get("role") or "").strip()
        person_name = (item.get("person_name") or "").strip()
        person_profile_url = (item.get("person_profile_url") or "").strip()
        linkedin_url = (item.get("linkedin_url") or "").strip()
        role_order = str(item.get("role_order") or idx).strip() or str(idx)
        members.append(
            {
                "role": role,
                "person_name": person_name,
                "person_profile_url": person_profile_url,
                "linkedin_url": linkedin_url,
                "role_order": role_order,
            }
        )
    return members


def _keyword_role_people(members: List[Dict[str, str]], keyword: str) -> List[Dict[str, str]]:
    normalized_keyword = re.sub(r"[^a-z0-9]+", "", keyword.lower())
    out: List[Dict[str, str]] = []
    for member in members:
        normalized_role = re.sub(r"[^a-z0-9]+", "", (member.get("role", "") or "").lower())
        if normalized_keyword == "founder" and "cofounder" in normalized_role:
            continue
        if normalized_keyword and normalized_keyword in normalized_role:
            out.append(member)
    return out


def _members_to_role_csvs(members: List[Dict[str, str]], keyword: str) -> Tuple[str, str]:
    role_members = _keyword_role_people(members, keyword)
    return (
        _join_values([member.get("person_name", "") for member in role_members]),
        _join_values([member.get("person_profile_url", "") for member in role_members]),
    )


def _members_to_linkedin_csv(members: List[Dict[str, str]], keyword: str) -> str:
    role_members = _keyword_role_people(members, keyword)
    return _join_values([member.get("linkedin_url", "") for member in role_members])


def _candidate_to_member(candidate: Candidate, role_order: int) -> Dict[str, str]:
    return {
        "role": (candidate.role or "").strip(),
        "person_name": (candidate.name or "").strip(),
        "person_profile_url": (candidate.profile_url or "").strip(),
        "linkedin_url": "",
        "role_order": str(role_order),
    }


def _dedupe_team_members(members: List[Dict[str, str]]) -> List[Dict[str, str]]:
    seen: Set[Tuple[str, str, str]] = set()
    deduped: List[Dict[str, str]] = []
    for idx, member in enumerate(members, start=1):
        person_profile_url = (member.get("person_profile_url") or "").strip()
        person_name = (member.get("person_name") or "").strip()
        role = (member.get("role") or "").strip()
        key = (
            _normalize_cache_url(person_profile_url),
            person_name.lower(),
            role.lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        normalized_member = dict(member)
        normalized_member["role_order"] = str(member.get("role_order") or idx)
        deduped.append(normalized_member)
    return deduped


def _merge_company_rows(company_rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    role_rank = {"founder": 0, "cofounder": 1, "ceo": 2, "cto": 3}
    merged: Dict[str, Dict[str, str]] = {}
    role_lists: Dict[str, List[str]] = {}

    for row in company_rows:
        profile_url = (row.get("person_profile_url") or "").strip().lower()
        linkedin_url = (row.get("linkedin_url") or "").strip().lower()
        person_name = (row.get("person_name") or "").strip().lower()
        merge_key = profile_url or linkedin_url or person_name or f"row-{len(merged)}"

        if merge_key not in merged:
            merged[merge_key] = dict(row)
            role_lists[merge_key] = [row.get("role", "").strip()] if row.get("role", "").strip() else []
            continue

        existing = merged[merge_key]
        for field in ["person_name", "person_profile_url", "linkedin_url", "company_website", "status", "notes"]:
            if not existing.get(field) and row.get(field):
                existing[field] = row.get(field, "")

        if row.get("is_selected_target") == "yes":
            existing["is_selected_target"] = "yes"

        current_role = row.get("role", "").strip()
        if current_role and current_role not in role_lists[merge_key]:
            role_lists[merge_key].append(current_role)

        existing_order = existing.get("role_order", "").strip()
        row_order = row.get("role_order", "").strip()
        order_candidates = [value for value in [existing_order, row_order] if value.isdigit()]
        if order_candidates:
            existing["role_order"] = str(min(int(value) for value in order_candidates))

    merged_rows: List[Dict[str, str]] = []
    for merge_key, row in merged.items():
        roles = sorted(role_lists[merge_key], key=lambda role: role_rank.get(role, 99))
        row["role"] = "; ".join(roles)
        merged_rows.append(row)

    merged_rows.sort(
        key=lambda row: (
            row.get("company_name", ""),
            0 if row.get("is_selected_target") == "yes" else 1,
            row.get("role_order", "9999"),
            row.get("person_name", ""),
        )
    )
    return merged_rows


def _json_dumps(payload: Dict[str, str]) -> str:
    if not payload:
        return ""
    return json.dumps(payload, ensure_ascii=True, sort_keys=True)


def _json_loads_map(raw: str) -> Dict[str, str]:
    if not (raw or "").strip():
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    out: Dict[str, str] = {}
    for key, value in payload.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        normalized_key = _normalize_cache_url(key)
        if normalized_key and value.strip():
            out[normalized_key] = value.strip()
    return out


def _dedupe_preserve_order(values: List[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for value in values:
        normalized = _normalize_cache_url(value)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(value.strip())
    return out


def _load_csv_by_key(path: Path, key_fields: List[str]) -> Dict[str, Dict[str, str]]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        out: Dict[str, Dict[str, str]] = {}
        for row in reader:
            key = "||".join((row.get(field, "") or "").strip().lower() for field in key_fields)
            out[key] = row
        return out


def _write_csv_atomic(path: Path, rows: List[Dict[str, str]], columns: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in columns})
    tmp.replace(path)


def _input_keys(rows: List[Dict[str, str]], name_col: str, url_col: str) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []
    for row in rows:
        company_name = (row.get(name_col) or "").strip()
        company_url = (row.get(url_col) or "").strip()
        out.append((_key(company_name, company_url), company_name, company_url))
    return out


def _assert_upstream_coverage(
    current_phase: str,
    upstream_phase: str,
    keys: List[Tuple[str, str, str]],
    upstream_map: Dict[str, Dict[str, str]],
    logger: logging.Logger,
) -> None:
    if not keys:
        return

    matched = sum(1 for key, _, _ in keys if key in upstream_map)
    total = len(keys)
    ratio = matched / total

    logger.info(
        "%s upstream coverage from %s: %d/%d rows matched",
        current_phase,
        upstream_phase,
        matched,
        total,
    )

    # Allow a small amount of incompleteness from interrupted runs, but stop fast
    # when the mismatch is broad enough to indicate a systemic issue.
    if matched == 0 or ratio < 0.8:
        raise RuntimeError(
            f"{current_phase} aborted: only {matched}/{total} input rows matched {upstream_phase} output. "
            "This suggests the previous phase output is incomplete or keyed incorrectly."
        )


def _sleep_with_jitter(delay_ms: int, jitter_ms: int) -> None:
    if delay_ms <= 0 and jitter_ms <= 0:
        return
    delay = max(delay_ms, 0)
    if jitter_ms > 0:
        delay += random.randint(0, jitter_ms)
    if delay > 0:
        import time

        time.sleep(delay / 1000)


def _cap_reached(request_state: Dict[str, int]) -> bool:
    cap = request_state.get("cap", 0)
    count = request_state.get("count", 0)
    return cap > 0 and count >= cap


def _consume_request(request_state: Dict[str, int]) -> None:
    request_state["count"] = request_state.get("count", 0) + 1


def _wait_for_network_idle_soft(page, logger: logging.Logger, context_label: str) -> None:
    try:
        page.wait_for_load_state("networkidle")
    except PlaywrightTimeoutError:
        logger.debug("%s did not reach networkidle before timeout; continuing with current DOM.", context_label)


def run_phase1_team_fetch(
    context: BrowserContext,
    input_rows: List[Dict[str, str]],
    name_col: str,
    url_col: str,
    output_dir: Path,
    resume: bool,
    retry_statuses: Set[str],
    delay_ms: int,
    jitter_ms: int,
    max_consecutive_rate_limits: int,
    request_state: Dict[str, int],
    logger: logging.Logger,
) -> Dict[str, Dict[str, str]]:
    paths = _phase_paths(output_dir)
    phase1_csv = paths["phase1"]
    team_html_dir = output_dir / "cache" / "team_pages"
    team_html_dir.mkdir(parents=True, exist_ok=True)
    cache_index = _build_html_cache_index(team_html_dir)

    existing = _load_csv_by_key(phase1_csv, ["company_name", "company_url"]) if resume else {}
    out_map: Dict[str, Dict[str, str]] = dict(existing)

    keys = _input_keys(input_rows, name_col, url_col)
    page = context.pages[0] if context.pages else context.new_page()

    logger.info("Phase 1: Downloading team pages")
    consecutive_429 = 0

    for idx, (k, company_name, company_url) in enumerate(keys, start=1):
        if not company_name or not company_url:
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "team_url": "",
                "team_html_path": "",
                "status": "page_error",
                "notes": "Missing company name or company URL in input row.",
            }
            continue

        if resume and k in existing and (existing[k].get("status") or "") not in retry_statuses:
            out_map[k] = existing[k]
            continue

        if _cap_reached(request_state):
            logger.error("Stopping Phase 1: hard request cap reached (%d).", request_state.get("cap", 0))
            for rem_k, rem_name, rem_url in keys[idx - 1 :]:
                if rem_k in out_map:
                    continue
                out_map[rem_k] = {
                    "company_name": rem_name,
                    "company_url": rem_url,
                    "team_url": _with_team_query(rem_url) if rem_url else "",
                    "team_html_path": "",
                    "status": "page_error",
                    "notes": f"Hard request cap reached ({request_state.get('cap', 0)}).",
                }
            break

        logger.info("[P1 %d/%d] %s", idx, len(keys), company_name)
        team_url = _with_team_query(company_url)
        status = "success"
        notes = ""
        team_html_path = ""
        cached_team_path = cache_index.get(_normalize_cache_url(team_url))

        if cached_team_path and cached_team_path.exists():
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "team_url": team_url,
                "team_html_path": str(cached_team_path),
                "status": "success",
                "notes": "Reused cached team HTML.",
            }
            _write_csv_atomic(phase1_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE1_COLUMNS)
            continue

        try:
            _consume_request(request_state)
            page.goto(team_url, wait_until="domcontentloaded")
            _wait_for_network_idle_soft(page, logger, f"Team page {team_url}")

            if _is_rate_limited_page(page):
                status = "page_error"
                notes = "rate_limited_429: Finder request limit reached on team page."
                consecutive_429 += 1
            elif _is_challenge_page(page):
                if not wait_for_security_challenge(page, logger, f"team page {team_url}"):
                    status = "page_error"
                    notes = "Security challenge page detected on team page."
                    consecutive_429 = 0
                elif _is_rate_limited_page(page):
                    status = "page_error"
                    notes = "rate_limited_429: Finder request limit reached on team page after security clearance."
                    consecutive_429 += 1
                else:
                    slug = _safe_slug(urlparse(company_url).path.split("/")[-1], f"company-{idx:04d}")
                    html_path = team_html_dir / f"{idx:04d}_{slug}.html"
                    html_path.write_text(page.content(), encoding="utf-8")
                    team_html_path = str(html_path)
                    cache_index[_normalize_cache_url(team_url)] = html_path
                    consecutive_429 = 0
            else:
                slug = _safe_slug(urlparse(company_url).path.split("/")[-1], f"company-{idx:04d}")
                html_path = team_html_dir / f"{idx:04d}_{slug}.html"
                html_path.write_text(page.content(), encoding="utf-8")
                team_html_path = str(html_path)
                cache_index[_normalize_cache_url(team_url)] = html_path
                consecutive_429 = 0
        except Exception as exc:  # noqa: BLE001
            status = "page_error"
            notes = f"Unhandled error during team fetch: {type(exc).__name__}: {exc}"
            consecutive_429 = 0

        out_map[k] = {
            "company_name": company_name,
            "company_url": company_url,
            "team_url": team_url,
            "team_html_path": team_html_path,
            "status": status,
            "notes": notes,
        }

        _write_csv_atomic(phase1_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE1_COLUMNS)

        if consecutive_429 >= max_consecutive_rate_limits:
            logger.error("Stopping Phase 1 early after %d consecutive 429 pages.", consecutive_429)
            for rem_k, rem_name, rem_url in keys[idx:]:
                if rem_k in out_map:
                    continue
                out_map[rem_k] = {
                    "company_name": rem_name,
                    "company_url": rem_url,
                    "team_url": _with_team_query(rem_url) if rem_url else "",
                    "team_html_path": "",
                    "status": "page_error",
                    "notes": "Not fetched due to early stop after consecutive 429 pages.",
                }
            break

        _sleep_with_jitter(delay_ms, jitter_ms)

    _write_csv_atomic(phase1_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE1_COLUMNS)
    return out_map


def run_phase2_target_extract(
    context: BrowserContext,
    input_rows: List[Dict[str, str]],
    name_col: str,
    url_col: str,
    output_dir: Path,
    resume: bool,
    retry_statuses: Set[str],
    logger: logging.Logger,
) -> Dict[str, Dict[str, str]]:
    paths = _phase_paths(output_dir)
    phase1_map = _load_csv_by_key(paths["phase1"], ["company_name", "company_url"])
    phase2_csv = paths["phase2"]
    existing = _load_csv_by_key(phase2_csv, ["company_name", "company_url"]) if resume else {}
    out_map: Dict[str, Dict[str, str]] = dict(existing)

    keys = _input_keys(input_rows, name_col, url_col)
    parse_page = context.new_page()

    logger.info("Phase 2: Extracting leadership roles + website from saved team pages")
    _assert_upstream_coverage("Phase 2", "Phase 1", keys, phase1_map, logger)

    for idx, (k, company_name, company_url) in enumerate(keys, start=1):
        if resume and k in existing and (existing[k].get("status") or "") not in retry_statuses and "team_members_json" in existing[k]:
            out_map[k] = existing[k]
            continue

        p1 = phase1_map.get(k, {})
        if (p1.get("status") or "") != "success":
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "company_website": "",
                "team_members_json": "",
                "founder_names": "",
                "founder_profile_urls": "",
                "founder_linkedin_urls": "",
                "cofounder_names": "",
                "cofounder_profile_urls": "",
                "cofounder_linkedin_urls": "",
                "ceo_names": "",
                "ceo_profile_urls": "",
                "ceo_linkedin_urls": "",
                "cto_names": "",
                "cto_profile_urls": "",
                "cto_linkedin_urls": "",
                "selected_role": "",
                "person_name": "",
                "person_profile_url": "",
                "status": "page_error",
                "notes": p1.get("notes", "Phase 1 row missing or failed."),
            }
            continue

        html_path = Path(p1.get("team_html_path", ""))
        if not html_path.exists():
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "company_website": "",
                "team_members_json": "",
                "founder_names": "",
                "founder_profile_urls": "",
                "founder_linkedin_urls": "",
                "cofounder_names": "",
                "cofounder_profile_urls": "",
                "cofounder_linkedin_urls": "",
                "ceo_names": "",
                "ceo_profile_urls": "",
                "ceo_linkedin_urls": "",
                "cto_names": "",
                "cto_profile_urls": "",
                "cto_linkedin_urls": "",
                "selected_role": "",
                "person_name": "",
                "person_profile_url": "",
                "status": "page_error",
                "notes": "Saved team HTML not found.",
            }
            continue

        logger.info("[P2 %d/%d] %s", idx, len(keys), company_name)
        try:
            parse_page.set_content(html_path.read_text(encoding="utf-8"), wait_until="domcontentloaded")
            candidates = _extract_team_candidates(parse_page, logger, base_url=company_url)
            company_website = _extract_company_website(parse_page)
        except Exception as exc:  # noqa: BLE001
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "company_website": "",
                "team_members_json": "",
                "founder_names": "",
                "founder_profile_urls": "",
                "founder_linkedin_urls": "",
                "cofounder_names": "",
                "cofounder_profile_urls": "",
                "cofounder_linkedin_urls": "",
                "ceo_names": "",
                "ceo_profile_urls": "",
                "ceo_linkedin_urls": "",
                "cto_names": "",
                "cto_profile_urls": "",
                "cto_linkedin_urls": "",
                "selected_role": "",
                "person_name": "",
                "person_profile_url": "",
                "status": "page_error",
                "notes": f"Team HTML parse error: {type(exc).__name__}: {exc}",
            }
            continue

        team_members = _dedupe_team_members([_candidate_to_member(candidate, role_order=i) for i, candidate in enumerate(candidates, start=1)])
        founder_names, founder_urls = _members_to_role_csvs(team_members, "founder")
        cofounder_names, cofounder_urls = _members_to_role_csvs(team_members, "cofounder")
        ceo_names, ceo_urls = _members_to_role_csvs(team_members, "ceo")
        cto_names, cto_urls = _members_to_role_csvs(team_members, "cto")

        if not team_members:
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "company_website": company_website,
                "team_members_json": "",
                "founder_names": founder_names,
                "founder_profile_urls": founder_urls,
                "founder_linkedin_urls": "",
                "cofounder_names": cofounder_names,
                "cofounder_profile_urls": cofounder_urls,
                "cofounder_linkedin_urls": "",
                "ceo_names": ceo_names,
                "ceo_profile_urls": ceo_urls,
                "ceo_linkedin_urls": "",
                "cto_names": cto_names,
                "cto_profile_urls": cto_urls,
                "cto_linkedin_urls": "",
                "selected_role": "",
                "person_name": "",
                "person_profile_url": "",
                "status": "no_target_found",
                "notes": "No visible team members found in saved team page.",
            }
        else:
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "company_website": company_website,
                "team_members_json": _serialize_team_members(team_members),
                "founder_names": founder_names,
                "founder_profile_urls": founder_urls,
                "founder_linkedin_urls": "",
                "cofounder_names": cofounder_names,
                "cofounder_profile_urls": cofounder_urls,
                "cofounder_linkedin_urls": "",
                "ceo_names": ceo_names,
                "ceo_profile_urls": ceo_urls,
                "ceo_linkedin_urls": "",
                "cto_names": cto_names,
                "cto_profile_urls": cto_urls,
                "cto_linkedin_urls": "",
                "selected_role": "",
                "person_name": "",
                "person_profile_url": "",
                "status": "success",
                "notes": f"Extracted {len(team_members)} team members from saved team page.",
            }

        _write_csv_atomic(phase2_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE2_COLUMNS)

    _write_csv_atomic(phase2_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE2_COLUMNS)
    parse_page.close()
    return out_map


def run_phase3_profile_fetch(
    context: BrowserContext,
    input_rows: List[Dict[str, str]],
    name_col: str,
    url_col: str,
    output_dir: Path,
    resume: bool,
    retry_statuses: Set[str],
    delay_ms: int,
    jitter_ms: int,
    max_consecutive_rate_limits: int,
    request_state: Dict[str, int],
    logger: logging.Logger,
) -> Dict[str, Dict[str, str]]:
    paths = _phase_paths(output_dir)
    phase2_map = _load_csv_by_key(paths["phase2"], ["company_name", "company_url"])
    phase3_csv = paths["phase3"]
    existing = _load_csv_by_key(phase3_csv, ["company_name", "company_url"]) if resume else {}
    out_map: Dict[str, Dict[str, str]] = dict(existing)

    keys = _input_keys(input_rows, name_col, url_col)
    profile_html_dir = output_dir / "cache" / "profile_pages"
    profile_html_dir.mkdir(parents=True, exist_ok=True)
    cache_index = _build_html_cache_index(profile_html_dir)
    cache_index = _augment_profile_cache_index_from_phase3(cache_index, phase3_csv)
    page = context.new_page()

    logger.info("Phase 3: Downloading or reusing cached profile pages for all relevant people")
    _assert_upstream_coverage("Phase 3", "Phase 2", keys, phase2_map, logger)
    consecutive_429 = 0

    for idx, (k, company_name, company_url) in enumerate(keys, start=1):
        if resume and k in existing and (existing[k].get("status") or "") not in retry_statuses and existing[k].get("profile_html_paths_json", ""):
            out_map[k] = existing[k]
            continue

        p2 = phase2_map.get(k, {})
        p2_status = (p2.get("status") or "").strip()
        team_members = _deserialize_team_members(p2.get("team_members_json", ""))
        requested_profile_urls = _dedupe_preserve_order([member.get("person_profile_url", "") for member in team_members])

        if p2_status == "page_error":
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "person_profile_url": "",
                "profile_html_path": "",
                "profile_html_paths_json": "",
                "status": p2_status or "page_error",
                "notes": p2.get("notes", "Phase 2 row missing or no target."),
            }
            continue

        if not requested_profile_urls:
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "person_profile_url": "",
                "profile_html_path": "",
                "profile_html_paths_json": "",
                "status": p2_status or "no_target_found",
                "notes": p2.get("notes", "Phase 2 produced no relevant profile URLs."),
            }
            continue

        if _cap_reached(request_state):
            logger.error("Stopping Phase 3: hard request cap reached (%d).", request_state.get("cap", 0))
            for rem_k, rem_name, rem_url in keys[idx - 1 :]:
                if rem_k in out_map:
                    continue
                out_map[rem_k] = {
                    "company_name": rem_name,
                    "company_url": rem_url,
                    "person_profile_url": "",
                    "profile_html_path": "",
                    "profile_html_paths_json": "",
                    "status": "page_error",
                    "notes": f"Hard request cap reached ({request_state.get('cap', 0)}).",
                }
            break

        logger.info("[P3 %d/%d] %s", idx, len(keys), company_name)

        profile_path_map: Dict[str, str] = {}
        fetch_errors: List[str] = []

        for profile_url in requested_profile_urls:
            normalized_profile_url = _normalize_cache_url(profile_url)
            cached_profile_path = cache_index.get(normalized_profile_url)

            if cached_profile_path and cached_profile_path.exists():
                profile_path_map[normalized_profile_url] = str(cached_profile_path)
                continue

            if _cap_reached(request_state):
                fetch_errors.append(f"Hard request cap reached before fetching {profile_url}.")
                break

            try:
                _consume_request(request_state)
                page.goto(profile_url, wait_until="domcontentloaded")
                _wait_for_network_idle_soft(page, logger, f"Profile page {profile_url}")

                if _is_rate_limited_page(page):
                    fetch_errors.append(f"rate_limited_429: Finder request limit reached on profile page {profile_url}.")
                    consecutive_429 += 1
                    continue

                if _is_challenge_page(page):
                    if not wait_for_security_challenge(page, logger, f"profile page {profile_url}"):
                        fetch_errors.append(f"Security challenge page detected on profile page {profile_url}.")
                        consecutive_429 = 0
                        continue
                    if _is_rate_limited_page(page):
                        fetch_errors.append(
                            f"rate_limited_429: Finder request limit reached on profile page {profile_url} after security clearance."
                        )
                        consecutive_429 += 1
                        continue

                slug = _safe_slug(profile_url.split("/")[-1], f"profile-{idx:04d}")
                html_path = profile_html_dir / f"{idx:04d}_{slug}.html"
                html_path.write_text(page.content(), encoding="utf-8")
                cache_index[normalized_profile_url] = html_path
                profile_path_map[normalized_profile_url] = str(html_path)
                consecutive_429 = 0
            except Exception as exc:  # noqa: BLE001
                fetch_errors.append(f"Unhandled profile fetch error for {profile_url}: {type(exc).__name__}: {exc}")
                consecutive_429 = 0

            if consecutive_429 >= max_consecutive_rate_limits:
                break

            _sleep_with_jitter(delay_ms, jitter_ms)

        profile_html_path = ""

        if profile_path_map:
            status = "success"
            notes = p2.get("notes", "")
            if fetch_errors:
                notes = "; ".join([notes] + fetch_errors).strip("; ").strip()
        else:
            status = "page_error"
            notes = "; ".join(fetch_errors) or p2.get("notes", "No profile HTML could be fetched or reused.")

        out_map[k] = {
            "company_name": company_name,
            "company_url": company_url,
            "person_profile_url": "",
            "profile_html_path": profile_html_path,
            "profile_html_paths_json": _json_dumps(profile_path_map),
            "status": status,
            "notes": notes,
        }

        _write_csv_atomic(phase3_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE3_COLUMNS)

        if consecutive_429 >= max_consecutive_rate_limits:
            logger.error("Stopping Phase 3 early after %d consecutive 429 pages.", consecutive_429)
            for rem_k, rem_name, rem_url in keys[idx:]:
                if rem_k in out_map:
                    continue
                out_map[rem_k] = {
                    "company_name": rem_name,
                    "company_url": rem_url,
                    "person_profile_url": "",
                    "profile_html_path": "",
                    "profile_html_paths_json": "",
                    "status": "page_error",
                    "notes": "Not fetched due to early stop after consecutive 429 pages.",
                }
            break

    _write_csv_atomic(phase3_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE3_COLUMNS)
    page.close()
    return out_map


def run_phase4_linkedin_extract(
    context: BrowserContext,
    input_rows: List[Dict[str, str]],
    name_col: str,
    url_col: str,
    output_dir: Path,
    resume: bool,
    retry_statuses: Set[str],
    logger: logging.Logger,
) -> Dict[str, Dict[str, str]]:
    paths = _phase_paths(output_dir)
    phase2_map = _load_csv_by_key(paths["phase2"], ["company_name", "company_url"])
    phase3_map = _load_csv_by_key(paths["phase3"], ["company_name", "company_url"])
    phase4_csv = paths["phase4"]
    existing = _load_csv_by_key(phase4_csv, ["company_name", "company_url"]) if resume else {}
    out_map: Dict[str, Dict[str, str]] = dict(existing)

    keys = _input_keys(input_rows, name_col, url_col)
    parse_page = context.new_page()

    logger.info("Phase 4: Extracting LinkedIn from saved profile pages")
    _assert_upstream_coverage("Phase 4", "Phase 3", keys, phase3_map, logger)
    for idx, (k, company_name, company_url) in enumerate(keys, start=1):
        if resume and k in existing and (existing[k].get("status") or "") not in retry_statuses:
            out_map[k] = existing[k]
            continue

        p2 = phase2_map.get(k, {})
        p3 = phase3_map.get(k, {})

        p2_status = (p2.get("status") or "").strip()
        team_members = _deserialize_team_members(p2.get("team_members_json", ""))

        if p2_status == "page_error":
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "person_profile_url": "",
                "person_name": "",
                "linkedin_url": "",
                "team_members_json": "",
                "founder_linkedin_urls": "",
                "cofounder_linkedin_urls": "",
                "ceo_linkedin_urls": "",
                "cto_linkedin_urls": "",
                "status": p2_status or "page_error",
                "notes": p2.get("notes", "Phase 2 row missing or no target."),
            }
            continue

        profile_path_map = _json_loads_map(p3.get("profile_html_paths_json", ""))
        p3_status = (p3.get("status") or "").strip()
        if p3_status != "success" or not profile_path_map:
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "person_profile_url": "",
                "person_name": "",
                "linkedin_url": "",
                "team_members_json": _serialize_team_members(team_members),
                "founder_linkedin_urls": "",
                "cofounder_linkedin_urls": "",
                "ceo_linkedin_urls": "",
                "cto_linkedin_urls": "",
                "status": p2_status or "page_error",
                "notes": p3.get("notes", "Phase 3 profile HTML missing or failed."),
            }
            continue

        logger.info("[P4 %d/%d] %s", idx, len(keys), company_name)
        try:
            parsed_profiles: Dict[str, Dict[str, str]] = {}
            for normalized_profile_url, html_path_str in profile_path_map.items():
                profile_html = Path(html_path_str)
                if not profile_html.exists():
                    continue

                parse_page.set_content(profile_html.read_text(encoding="utf-8"), wait_until="domcontentloaded")
                parsed_profiles[normalized_profile_url] = {
                    "person_name": _extract_profile_name(parse_page),
                    "linkedin_url": _extract_visible_linkedin_url(parse_page),
                }
        except Exception as exc:  # noqa: BLE001
            out_map[k] = {
                "company_name": company_name,
                "company_url": company_url,
                "person_profile_url": "",
                "person_name": "",
                "linkedin_url": "",
                "team_members_json": _serialize_team_members(team_members),
                "founder_linkedin_urls": "",
                "cofounder_linkedin_urls": "",
                "ceo_linkedin_urls": "",
                "cto_linkedin_urls": "",
                "status": "page_error",
                "notes": f"Profile HTML parse error: {type(exc).__name__}: {exc}",
            }
            continue

        enriched_members: List[Dict[str, str]] = []
        for index, member in enumerate(team_members, start=1):
            normalized_profile_url = _normalize_cache_url(member.get("person_profile_url", ""))
            parsed_profile = parsed_profiles.get(normalized_profile_url, {})
            enriched_members.append(
                {
                    "role": member.get("role", ""),
                    "person_name": parsed_profile.get("person_name", "") or member.get("person_name", ""),
                    "person_profile_url": member.get("person_profile_url", ""),
                    "linkedin_url": parsed_profile.get("linkedin_url", ""),
                    "role_order": member.get("role_order", str(index)),
                }
            )

        founder_linkedin_urls = _members_to_linkedin_csv(enriched_members, "founder")
        cofounder_linkedin_urls = _members_to_linkedin_csv(enriched_members, "cofounder")
        ceo_linkedin_urls = _members_to_linkedin_csv(enriched_members, "ceo")
        cto_linkedin_urls = _members_to_linkedin_csv(enriched_members, "cto")

        linkedin_count = sum(1 for member in enriched_members if member.get("linkedin_url"))
        if not enriched_members:
            status = p2_status or "no_target_found"
            notes = p2.get("notes", "No visible team members were available for profile parsing.")
        elif linkedin_count:
            status = "success"
            notes = f"Extracted LinkedIn URLs for {linkedin_count}/{len(enriched_members)} team members."
        else:
            status = "no_linkedin_visible"
            notes = "LinkedIn URL not visible on saved team member profiles."

        out_map[k] = {
            "company_name": company_name,
            "company_url": company_url,
            "person_profile_url": "",
            "person_name": "",
            "linkedin_url": "",
            "team_members_json": _serialize_team_members(enriched_members),
            "founder_linkedin_urls": founder_linkedin_urls,
            "cofounder_linkedin_urls": cofounder_linkedin_urls,
            "ceo_linkedin_urls": ceo_linkedin_urls,
            "cto_linkedin_urls": cto_linkedin_urls,
            "status": status,
            "notes": notes,
        }

        _write_csv_atomic(phase4_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE4_COLUMNS)

    _write_csv_atomic(phase4_csv, [out_map[x[0]] for x in keys if x[0] in out_map], PHASE4_COLUMNS)
    parse_page.close()
    return out_map


def write_final_results_from_phases(
    input_rows: List[Dict[str, str]],
    name_col: str,
    url_col: str,
    output_csv: Path,
    output_dir: Path,
) -> None:
    paths = _phase_paths(output_dir)
    phase2_map = _load_csv_by_key(paths["phase2"], ["company_name", "company_url"])
    phase4_map = _load_csv_by_key(paths["phase4"], ["company_name", "company_url"])

    final_rows: List[Dict[str, str]] = []
    for row in input_rows:
        company_name = (row.get(name_col) or "").strip()
        company_url = (row.get(url_col) or "").strip()
        k = _key(company_name, company_url)

        p2 = phase2_map.get(k, {})
        p4 = phase4_map.get(k, {})
        company_website = p2.get("company_website", "")
        default_status = p4.get("status", p2.get("status", "page_error"))
        default_notes = p4.get("notes", p2.get("notes", "No phase output found for row."))
        enriched_members = _deserialize_team_members(p4.get("team_members_json", "")) or _deserialize_team_members(p2.get("team_members_json", ""))

        company_rows: List[Dict[str, str]] = []
        for member in enriched_members:
            row_status = "success" if member.get("linkedin_url", "").strip() else ("no_linkedin_visible" if member.get("person_profile_url", "").strip() else default_status)
            company_rows.append(
                {
                    "company_name": company_name,
                    "company_url": company_url,
                    "company_website": company_website,
                    "role": member.get("role", ""),
                    "role_order": member.get("role_order", ""),
                    "person_name": member.get("person_name", ""),
                    "person_profile_url": member.get("person_profile_url", ""),
                    "linkedin_url": member.get("linkedin_url", ""),
                    "is_selected_target": "no",
                    "status": row_status,
                    "notes": default_notes,
                }
            )

        if not company_rows:
            company_rows.append(
                {
                    "company_name": company_name,
                    "company_url": company_url,
                    "company_website": company_website,
                    "role": "",
                    "role_order": "",
                    "person_name": "",
                    "person_profile_url": "",
                    "linkedin_url": "",
                    "is_selected_target": "no",
                    "status": default_status,
                    "notes": default_notes,
                }
            )

        final_rows.extend(_merge_company_rows(company_rows))

    write_results_atomic(output_csv, final_rows)


def run_selected_phases(
    context: BrowserContext,
    phase: str,
    input_rows: List[Dict[str, str]],
    name_col: str,
    url_col: str,
    output_csv: Path,
    output_dir: Path,
    resume: bool,
    retry_statuses: Set[str],
    delay_ms: int,
    jitter_ms: int,
    max_consecutive_rate_limits: int,
    hard_request_cap: int,
    logger: logging.Logger,
) -> None:
    phases = ["phase1", "phase2", "phase3", "phase4"] if phase == "all" else [phase]
    request_state = {"count": 0, "cap": hard_request_cap}

    for current in phases:
        if current == "phase1":
            run_phase1_team_fetch(
                context=context,
                input_rows=input_rows,
                name_col=name_col,
                url_col=url_col,
                output_dir=output_dir,
                resume=resume,
                retry_statuses=retry_statuses,
                delay_ms=delay_ms,
                jitter_ms=jitter_ms,
                max_consecutive_rate_limits=max_consecutive_rate_limits,
                request_state=request_state,
                logger=logger,
            )
        elif current == "phase2":
            run_phase2_target_extract(
                context=context,
                input_rows=input_rows,
                name_col=name_col,
                url_col=url_col,
                output_dir=output_dir,
                resume=resume,
                retry_statuses=retry_statuses,
                logger=logger,
            )
        elif current == "phase3":
            run_phase3_profile_fetch(
                context=context,
                input_rows=input_rows,
                name_col=name_col,
                url_col=url_col,
                output_dir=output_dir,
                resume=resume,
                retry_statuses=retry_statuses,
                delay_ms=delay_ms,
                jitter_ms=jitter_ms,
                max_consecutive_rate_limits=max_consecutive_rate_limits,
                request_state=request_state,
                logger=logger,
            )
        elif current == "phase4":
            run_phase4_linkedin_extract(
                context=context,
                input_rows=input_rows,
                name_col=name_col,
                url_col=url_col,
                output_dir=output_dir,
                resume=resume,
                retry_statuses=retry_statuses,
                logger=logger,
            )

    logger.info("Request usage this run: %d/%d", request_state.get("count", 0), request_state.get("cap", 0))

    write_final_results_from_phases(
        input_rows=input_rows,
        name_col=name_col,
        url_col=url_col,
        output_csv=output_csv,
        output_dir=output_dir,
    )

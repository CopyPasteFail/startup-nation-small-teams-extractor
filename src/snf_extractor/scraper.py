from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from playwright.sync_api import BrowserContext, Page, Playwright, TimeoutError as PlaywrightTimeoutError

TARGET_STATUSES = {"success", "no_target_found", "no_linkedin_visible", "page_error", "ambiguous_match"}


@dataclass
class Candidate:
    role: str
    name: str
    profile_url: str


def _normalize_role(raw_role: str) -> str:
    role = _normalize_space(raw_role)
    role = re.sub(r"\bCTE\b", "CTO", role, flags=re.IGNORECASE)
    role = re.sub(r"\s*[/|]\s*", " / ", role)
    role = re.sub(r"\s*&\s*", " & ", role)
    return role


def _normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _with_team_query(url: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["section"] = "team"
    return urlunparse(parsed._replace(query=urlencode(query)))


def create_context(
    playwright: Playwright,
    headless: bool,
    timeout_ms: int,
    storage_state: Optional[str],
    user_data_dir: Optional[str],
    channel: Optional[str],
) -> Tuple[BrowserContext, bool]:
    if user_data_dir:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=user_data_dir,
            headless=headless,
            channel=channel or "chrome",
            viewport={"width": 1400, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        context.set_default_timeout(timeout_ms)
        return context, True

    browser = playwright.chromium.launch(
        headless=headless,
        channel=channel or "chrome",
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(storage_state=storage_state if storage_state else None)
    context.set_default_timeout(timeout_ms)
    return context, False


def wait_for_manual_login(page: Page, login_url: str, timeout_seconds: int, logger: logging.Logger) -> None:
    page.goto(login_url, wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")

    timeout_seconds = max(timeout_seconds, 0)
    logger.info(
        "Manual login mode active. Please sign in now. Extraction will start after %s seconds.",
        timeout_seconds,
    )

    deadline = time.time() + timeout_seconds
    last_bucket = None

    while time.time() < deadline:
        remaining = int(deadline - time.time())
        bucket = remaining // 15
        if bucket != last_bucket:
            last_bucket = bucket
            logger.info("Manual login wait... %ss remaining", max(remaining, 0))
        time.sleep(1)

    logger.info("Manual login wait finished. Starting extraction.")


def wait_for_security_challenge(
    page: Page,
    logger: logging.Logger,
    context_label: str,
    timeout_seconds: int = 300,
) -> bool:
    if not _is_challenge_page(page):
        return True

    timeout_seconds = max(timeout_seconds, 0)
    logger.warning(
        "Security challenge detected on %s. Please solve it in the open browser. Waiting up to %s seconds.",
        context_label,
        timeout_seconds,
    )

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if _is_rate_limited_page(page):
            logger.error("Stopped waiting on %s because Finder returned a rate limit page.", context_label)
            return False

        if not _is_challenge_page(page):
            logger.info("Security challenge cleared for %s.", context_label)
            return True

        time.sleep(2)

    logger.error("Timed out waiting for manual security clearance on %s.", context_label)
    return False


def _get_body_text(page: Page) -> str:
    try:
        return _normalize_space(page.locator("body").inner_text()).lower()
    except Exception:  # noqa: BLE001
        return ""


def _is_challenge_page(page: Page) -> bool:
    title = (page.title() or "").lower()
    body = _get_body_text(page)
    return (
        "just a moment" in title
        or "performing security verification" in body
        or "this website uses a security service" in body
        or "cloudflare" in body
    )


def _is_rate_limited_page(page: Page) -> bool:
    title = (page.title() or "").lower()
    body = _get_body_text(page)
    return (
        "429" in title
        or "exceeded the limit of requests" in body
        or "429 :(" in body
        or "too many requests" in body
    )


def _wait_for_team_content(page: Page, logger: logging.Logger, max_wait_seconds: int = 25) -> None:
    deadline = time.time() + max_wait_seconds
    while time.time() < deadline:
        if _is_rate_limited_page(page):
            return

        if _is_challenge_page(page):
            logger.debug("Detected security challenge page, waiting...")
            time.sleep(2)
            continue

        count = page.locator('a.member[href], a[href*="/user/profile/"]').count()
        if count > 0:
            return

        time.sleep(1)


def _ensure_team_section(page: Page, company_url: str, logger: logging.Logger) -> None:
    page.goto(company_url, wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")

    clicked = False
    for locator in [
        page.get_by_role("tab", name=re.compile(r"^team$", re.I)),
        page.get_by_role("link", name=re.compile(r"^team$", re.I)),
        page.get_by_role("button", name=re.compile(r"^team$", re.I)),
    ]:
        if locator.count() > 0:
            locator.first.click()
            clicked = True
            page.wait_for_load_state("networkidle")
            break

    if not clicked:
        team_url = _with_team_query(company_url)
        logger.debug("Team tab not found, using query URL: %s", team_url)
        page.goto(team_url, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")

    _wait_for_team_content(page, logger)


def _extract_team_candidates(page: Page, logger: logging.Logger, base_url: Optional[str] = None) -> List[Candidate]:
    raw = page.evaluate(
        """
        (baseUrl) => {
          const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
          const out = [];
          const seen = new Set();

          const anchors = Array.from(document.querySelectorAll('a.member[href], a[href*="/user/profile/"]'));
          for (const a of anchors) {
            const text = clean(a.innerText || a.textContent || '');
            if (!text) continue;

            const href = a.getAttribute('href') || '';
            const absoluteHref = href ? new URL(href, baseUrl || location.href).href : '';

            const lines = (a.innerText || '').split('\\n').map(clean).filter(Boolean);
            let name = '';
            const initialsRegex = /^[A-Z]{1,3}$/;

            const explicitNameNode = a.querySelector('.team-member-text-content [text], .team-member-text-content div[text], .team-member-text-content div');
            const explicitName = clean(explicitNameNode ? explicitNameNode.textContent : '').replace(/^@+/, '');
            if (explicitName && !initialsRegex.test(explicitName)) {
              name = explicitName;
            }

            if (!name) {
              const candidateLine = lines.find((line) => !initialsRegex.test(line));
              if (candidateLine) name = candidateLine;
            }
            if (!name) {
              name = text.split('  ')[0].trim();
            }
            if (!name && href) {
              const slug = (href.split('/').filter(Boolean).pop() || '').replace(/[-_]+/g, ' ').trim();
              if (slug && !/^[A-Za-z0-9]{20,}$/.test(slug)) {
                name = slug.replace(/\\b\\w/g, (c) => c.toUpperCase());
              }
            }

            const roleLines = lines.filter((line, index) => {
              if (!line) return false;
              if (line === name) return false;
              if (index === 0 && line === name) return false;
              if (initialsRegex.test(line)) return false;
              if (/^connect$/i.test(line)) return false;
              return true;
            });
            let role = clean(roleLines.join(' / '));
            if (!role && text && name) {
              role = clean(text.replace(name, ''));
            }
            role = role
              .split('/')
              .map((part) => clean(part))
              .filter((part) => part && !initialsRegex.test(part) && !/^connect$/i.test(part))
              .join(' / ');

            if (!name && !absoluteHref) continue;

            const key = `${name}::${role}::${absoluteHref}`;
            if (seen.has(key)) continue;
            seen.add(key);
            out.push({ role, name, profile_url: absoluteHref });
          }

          return out;
        }
        """,
        base_url,
    )

    candidates: List[Candidate] = []
    for item in raw:
        role = _normalize_role(item.get("role", ""))
        name = _normalize_space(item.get("name", ""))
        profile_url = _normalize_space(item.get("profile_url", ""))
        if profile_url and not profile_url.startswith("http"):
            profile_url = urljoin(page.url, profile_url)
        candidates.append(Candidate(role=role, name=name, profile_url=profile_url))

    logger.debug("Extracted %d team candidates", len(candidates))
    return candidates


def _choose_candidate(candidates: List[Candidate]) -> Tuple[Optional[Candidate], bool, str]:
    if not candidates:
        return None, False, ""

    matches = [c for c in candidates if c.profile_url]
    if not matches:
        return None, False, ""

    matches.sort(key=lambda c: (0 if c.name else 1, len(c.name or "") * -1))
    selected = matches[0]
    ambiguous = len(matches) > 1
    note = ""
    if ambiguous:
        note = f"Multiple team members found ({len(matches)}); selected best available profile."
    return selected, ambiguous, note


def _extract_company_website(page: Page) -> str:
    website = page.evaluate(
        """
        () => {
          const candidateAnchors = [];

          const directSelectors = [
            '#social-links-website-container a[href]',
            '#social-links-container #social-links-website-container a[href]',
            '[id*="social-links"][id*="website"] a[href]',
          ];
          for (const sel of directSelectors) {
            document.querySelectorAll(sel).forEach((a) => candidateAnchors.push(a));
          }

          const allAnchors = Array.from(document.querySelectorAll('a[href]'));
          const sectionHintAnchors = allAnchors.filter((a) => {
            const rootText = ((a.closest('#entity-overview-social-container') || a.parentElement || {}).innerText || '').toLowerCase();
            return rootText.includes('web & social links') || rootText.includes('web and social links');
          });
          candidateAnchors.push(...sectionHintAnchors);

          const unique = [];
          const seen = new Set();
          for (const a of candidateAnchors) {
            const href = (a.getAttribute('href') || '').trim();
            if (!href) continue;
            const absolute = new URL(href, location.href).href;
            if (seen.has(absolute)) continue;
            seen.add(absolute);
            unique.push(absolute);
          }

          const preferred = unique.find((href) => {
            const lower = href.toLowerCase();
            return (
              lower.startsWith('http') &&
              !lower.includes('finder.startupnationcentral.org') &&
              !lower.includes('linkedin.com')
            );
          });

          if (preferred) return preferred;
          return unique[0] || '';
        }
        """
    )
    return _normalize_space(website)


def _extract_profile_name(page: Page) -> str:
    name = page.evaluate(
        """
        () => {
          const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
          const selectors = ['h1', 'h2', '[data-testid*="name"]', '.profile-name'];
          for (const sel of selectors) {
            const el = document.querySelector(sel);
            if (!el) continue;
            const t = clean(el.textContent || '');
            if (t && t.length <= 120) return t;
          }
          return '';
        }
        """
    )
    return _normalize_space(name)


def _extract_visible_linkedin_url(page: Page) -> str:
    url = page.evaluate(
        """
        () => {
          const anchors = Array.from(document.querySelectorAll('a[href*="linkedin.com"]'));
          const visible = anchors.filter((a) => {
            const style = window.getComputedStyle(a);
            const rect = a.getBoundingClientRect();
            return style && style.visibility !== 'hidden' && style.display !== 'none' && rect.width > 0 && rect.height > 0;
          });
          if (visible.length === 0) return '';

          const inProfile = visible.find((a) => /linkedin\\.com\\/in\\//i.test(a.href));
          if (inProfile) return inProfile.href;

          return visible[0].href || '';
        }
        """
    )
    return _normalize_space(url)


def process_company_row(
    page: Page,
    company_name: str,
    company_url: str,
    logger: logging.Logger,
) -> Dict[str, str]:
    result: Dict[str, str] = {
        "company_name": company_name,
        "company_url": company_url,
        "selected_role": "",
        "person_name": "",
        "person_profile_url": "",
        "linkedin_url": "",
        "status": "",
        "notes": "",
    }

    try:
        _ensure_team_section(page, company_url, logger)

        if _is_rate_limited_page(page):
            result["status"] = "page_error"
            result["notes"] = "rate_limited_429: Finder request limit reached on team page."
            return result

        if _is_challenge_page(page):
            result["status"] = "page_error"
            result["notes"] = "Security challenge page detected; authentication/verification not completed for this row."
            return result

        candidates = _extract_team_candidates(page, logger)
        selected, ambiguous, ambiguity_note = _choose_candidate(candidates)

        if not selected:
            result["status"] = "no_target_found"
            result["notes"] = "No visible team member profile was found on the Team section."
            return result

        result["selected_role"] = selected.role
        result["person_name"] = selected.name
        result["person_profile_url"] = selected.profile_url

        page.goto(selected.profile_url, wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")

        if _is_rate_limited_page(page):
            result["status"] = "page_error"
            result["notes"] = "rate_limited_429: Finder request limit reached on profile page."
            return result

        profile_name = _extract_profile_name(page)
        if profile_name:
            result["person_name"] = profile_name

        linkedin_url = _extract_visible_linkedin_url(page)
        result["linkedin_url"] = linkedin_url

        if linkedin_url:
            result["status"] = "ambiguous_match" if ambiguous else "success"
            result["notes"] = ambiguity_note
        else:
            result["status"] = "ambiguous_match" if ambiguous else "no_linkedin_visible"
            result["notes"] = ambiguity_note or "LinkedIn URL not visible on selected person profile."

        return result

    except PlaywrightTimeoutError as exc:
        result["status"] = "page_error"
        result["notes"] = f"Timeout while loading company or profile page: {exc}"
        return result
    except Exception as exc:  # noqa: BLE001
        result["status"] = "page_error"
        result["notes"] = f"Unhandled error: {type(exc).__name__}: {exc}"
        return result


def throttle(delay_ms: int) -> None:
    if delay_ms > 0:
        time.sleep(delay_ms / 1000)

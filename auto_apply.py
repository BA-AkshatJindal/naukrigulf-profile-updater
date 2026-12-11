"""
auto_apply.py
=============
Automated job application module for NaukriGulf.com.

Designed to run after the daily profile refresh:
  * Scans paginated NaukriGulf keyword & Gulf-location search pages.
  * Targets Easy Apply / direct NaukriGulf applications and skips external
    redirects, senior roles above experience ceiling, IT service/staffing firms,
    and duplicates tracked in `.applied_jobs.json`.
"""

import json
import os
import random
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

DEFAULT_EXCLUDE_COMPANIES = [
    "tcs", "tata consultancy", "infosys", "wipro", "hcl", "tech mahindra",
    "cognizant", "capgemini", "accenture", "deloitte", "ernst & young",
    "pwc", "kpmg", "genpact", "mphasis", "staffing", "consultancy",
    "recruitment", "manpower", "placements", "talent acquisition",
]

DEFAULT_TITLE_INCLUDE = [
    "product analyst", "associate product", "product manager", "product owner",
    "product operations", "product management", "product engineer", "apm",
    "business analyst", "business analytics", "technical analyst", "data analyst",
    "power bi", "functional analyst", "forward deployed", "solutions engineer",
    "solutions architect", "solutions specialist", "ai solutions", "ai engineer",
    "ai/ml", "ai ml", "artificial intelligence", "generative ai", "agentic ai",
    "llm", "genai",
]

DEFAULT_TITLE_EXCLUDE = [
    "principal", "director", "vice president", "head of", "sap ",
    "guidewire", "avaloq", "murex", "workday", "peoplesoft", "siebel",
    "fieldglass", "intern", "fresher",
]


def _csv_env(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return list(default or [])
    return [item.strip().strip('"').strip("'") for item in raw.split(",") if item.strip()]


def slugify_term(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def build_search_urls(keywords: list[str], locations: list[str], page_num: int = 1) -> list[tuple[str, str]]:
    """Builds NaukriGulf search URLs using verified /{role}-jobs-in-{loc} patterns."""
    urls: list[tuple[str, str]] = []
    suffix = f"-{page_num}" if page_num > 1 else ""
    for kw in keywords:
        kw_slug = slugify_term(kw)
        if not kw_slug:
            continue
        if locations:
            for loc in locations:
                loc_slug = slugify_term(loc)
                if not loc_slug:
                    continue
                url = f"https://www.naukrigulf.com/{kw_slug}-jobs-in-{loc_slug}{suffix}"
                urls.append((f"{kw} ({loc})", url))
        else:
            url = f"https://www.naukrigulf.com/{kw_slug}-jobs{suffix}"
            urls.append((kw, url))
    return urls


def parse_min_experience(exp_text: str) -> int | None:
    if not exp_text:
        return None
    m = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)", exp_text.lower())
    if m:
        return int(m.group(1))
    m_single = re.search(r"(\d+)\s*\+?\s*yr", exp_text.lower())
    return int(m_single.group(1)) if m_single else None


def extract_job_id(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"-jid-(\d+)", url)
    if m:
        return m.group(1)
    m_tail = re.search(r"(\d{6,})(?:[/?#]|$)", url)
    return m_tail.group(1) if m_tail else quote(url, safe="")[:64]


class AppliedJobsStore:
    """Tracks applied job IDs and daily counts in `.applied_jobs.json`."""

    def __init__(self, store_path: Path):
        self.store_path = store_path
        self.data = {"applied_ids": [], "daily_counts": {}, "history": []}
        self._load()

    def _load(self):
        if self.store_path.exists():
            try:
                loaded = json.loads(self.store_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data["applied_ids"] = list(loaded.get("applied_ids", []))
                    self.data["daily_counts"] = dict(loaded.get("daily_counts", {}))
                    self.data["history"] = list(loaded.get("history", []))
            except (json.JSONDecodeError, OSError):
                pass

    def save(self):
        try:
            self.store_path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        except OSError:
            pass

    def today_key(self) -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def count_today(self) -> int:
        return int(self.data["daily_counts"].get(self.today_key(), 0))

    def is_applied(self, job_id: str) -> bool:
        return bool(job_id) and job_id in self.data["applied_ids"]

    def record(self, job_id: str, title: str, company: str, url: str):
        if job_id and job_id not in self.data["applied_ids"]:
            self.data["applied_ids"].append(job_id)
        today = self.today_key()
        self.data["daily_counts"][today] = self.count_today() + 1
        self.data["history"].append({
            "job_id": job_id,
            "title": title,
            "company": company,
            "url": url,
            "applied_at": datetime.now().isoformat(),
        })
        self.data["applied_ids"] = self.data["applied_ids"][-2000:]
        self.data["history"] = self.data["history"][-500:]
        self.save()


class NaukriGulfJobApplier:
    """Finds and submits direct / Easy Apply applications on NaukriGulf."""

    def __init__(self, base_dir: Path, logger, dry_run: bool = False,
                 daily_limit: int | None = None, diagnostics_fn=None):
        self.base_dir = base_dir
        self.log = logger
        self.dry_run = dry_run
        self.diagnostics_fn = diagnostics_fn
        self.store = AppliedJobsStore(base_dir / ".applied_jobs.json")

        self.daily_limit = (
            daily_limit
            if daily_limit is not None
            else int(os.getenv("AUTO_APPLY_DAILY_LIMIT", "40"))
        )
        self.search_pages = max(1, int(os.getenv("AUTO_APPLY_SEARCH_PAGES", "4")))
        self.max_req_exp = int(os.getenv("AUTO_APPLY_MAX_REQ_EXP", "5"))
        self.keywords = _csv_env("AUTO_APPLY_KEYWORDS", ["Product Analyst", "Business Analyst"])
        self.locations = _csv_env("AUTO_APPLY_LOCATIONS", ["UAE", "Dubai"])
        self.title_include = [t.lower() for t in _csv_env("AUTO_APPLY_TITLE_INCLUDE", DEFAULT_TITLE_INCLUDE)]
        self.title_exclude = [t.lower() for t in _csv_env("AUTO_APPLY_TITLE_EXCLUDE", DEFAULT_TITLE_EXCLUDE)]
        self.exclude_companies = [c.lower() for c in _csv_env("AUTO_APPLY_EXCLUDE_COMPANIES", DEFAULT_EXCLUDE_COMPANIES)]
        self.min_delay = float(os.getenv("AUTO_APPLY_MIN_DELAY_SEC", "4"))
        self.max_delay = max(self.min_delay, float(os.getenv("AUTO_APPLY_MAX_DELAY_SEC", "9")))
        self._stop_all = False

    def _title_is_relevant(self, title: str) -> bool:
        t = (title or "").lower()
        if any(ex in t for ex in self.title_exclude):
            return False
        return any(inc in t for inc in self.title_include) if self.title_include else True

    def _company_is_excluded(self, company: str) -> bool:
        c = (company or "").lower()
        return any(ex in c for ex in self.exclude_companies)

    def _check_blocker(self, page) -> str | None:
        try:
            body = (page.locator("body").inner_text(timeout=3000) or "").lower()
        except Exception:
            return None
        for phrase in ("captcha", "verify you are human", "access denied", "daily quota", "limit exceeded"):
            if phrase in body:
                return phrase
        return None

    def _extract_card(self, card) -> dict | None:
        try:
            link = card.locator("a.info-position").first
            href = (link.get_attribute("href") or "").strip()
            title = (card.locator("p.designation-title").first.inner_text() or "").strip()
            company = ""
            if card.locator("p.info-org").count() > 0:
                company = (card.locator("p.info-org").first.inner_text() or "").strip()
            exp_text = ""
            if card.locator("li.info-exp").count() > 0:
                exp_text = (card.locator("li.info-exp").first.inner_text() or "").strip()
            full_text = (card.inner_text() or "").lower()
            if not title or not href:
                return None
            if href.startswith("/"):
                href = f"https://www.naukrigulf.com{href}"
            return {
                "job_id": extract_job_id(href),
                "title": title,
                "company": company or "Unknown",
                "exp_text": exp_text,
                "url": href,
                "has_easy_apply": "easy apply" in full_text,
            }
        except Exception:
            return None

    def _apply_via_card(self, page, context, info: dict) -> bool:
        title, company, url = info["title"], info["company"], info["url"]
        if self.dry_run:
            self.log.info(f"[DRY RUN] Would apply: {title} @ {company} ({url})")
            return False

        detail = context.new_page()
        try:
            detail.goto(url, wait_until="domcontentloaded", timeout=25000)
            detail.wait_for_timeout(3000)

            blocker = self._check_blocker(detail)
            if blocker:
                self.log.warning(f"Stopping auto-apply on blocker ({blocker}) at {title}")
                self._stop_all = True
                return False

            body_l = (detail.locator("body").inner_text(timeout=4000) or "").lower()
            if "already applied" in body_l:
                self.log.info(f"Already applied previously: {title} @ {company}")
                self.store.record(info["job_id"], title, company, url)
                return False

            if "apply on company" in body_l:
                self.log.info(f"Skip external site [{company}]: {title}")
                return False

            btn = None
            for sel in (
                "button:has-text('Easy Apply')",
                "button:has-text('Apply')",
                "a.btn:has-text('Apply')",
                "button[id*='apply']",
            ):
                loc = detail.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    btn = loc.first
                    break

            if not btn:
                self.log.info(f"Skip (no Apply button found) [{company}]: {title}")
                return False

            btn.click(timeout=8000)
            detail.wait_for_timeout(3000)

            after_l = (detail.locator("body").inner_text(timeout=4000) or "").lower()
            if any(ok in after_l for ok in ("applied successfully", "application sent", "already applied", "thank you for applying")):
                self.store.record(info["job_id"], title, company, url)
                self.log.info(f"Applied ({self.store.count_today()}/{self.daily_limit}) -> {title} @ {company}")
                return True

            self.log.info(f"Skip (unconfirmed/questionnaire) [{company}]: {title}")
            return False
        except PlaywrightTimeoutError:
            self.log.warning(f"Timeout applying to {title} @ {company}")
            return False
        except Exception as exc:
            self.log.warning(f"Error applying to {title} @ {company}: {exc}")
            return False
        finally:
            try:
                detail.close()
            except Exception:
                pass

    def run(self, page, context) -> dict:
        already_today = self.store.count_today()
        stats = {
            "applied_this_run": 0,
            "total_today": already_today,
            "applied_jobs": [],
            "skipped_irrelevant_title": 0,
            "skipped_experience": 0,
            "skipped_company": 0,
            "skipped_external": 0,
            "skipped_already_applied": 0,
            "stopped_reason": None,
        }

        remaining = self.daily_limit - already_today
        if remaining <= 0:
            self.log.info(f"Daily cap reached ({already_today}/{self.daily_limit}).")
            stats["stopped_reason"] = "daily_limit_reached"
            return stats

        self.log.info("=" * 60)
        self.log.info("NaukriGulf Auto-Apply starting")
        self.log.info(f"  Daily limit : {self.daily_limit} (applied today: {already_today}, remaining: {remaining})")
        self.log.info(f"  Keywords    : {', '.join(self.keywords)}")
        self.log.info(f"  Locations   : {', '.join(self.locations)}")
        self.log.info("=" * 60)

        for page_num in range(1, self.search_pages + 1):
            for label, url in build_search_urls(self.keywords, self.locations, page_num=page_num):
                if self._stop_all or self.store.count_today() >= self.daily_limit:
                    break

                self.log.info(f"Scanning [{label} | p{page_num}]: {url}")
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(3500)
                except Exception as exc:
                    self.log.warning(f"Could not open {url}: {exc}")
                    continue

                blocker = self._check_blocker(page)
                if blocker:
                    self.log.warning(f"Stopping on blocker ({blocker}) during search.")
                    self._stop_all = True
                    stats["stopped_reason"] = blocker
                    break

                cards = page.locator(".srp-tuple").all()
                self.log.info(f"Found {len(cards)} listing(s) on [{label} | p{page_num}].")
                if not cards:
                    continue

                for card in cards:
                    if self._stop_all or self.store.count_today() >= self.daily_limit:
                        break
                    info = self._extract_card(card)
                    if not info:
                        continue
                    if self.store.is_applied(info["job_id"]):
                        stats["skipped_already_applied"] += 1
                        continue
                    if not info["has_easy_apply"]:
                        stats["skipped_external"] += 1
                        continue
                    if not self._title_is_relevant(info["title"]):
                        stats["skipped_irrelevant_title"] += 1
                        continue
                    if self._company_is_excluded(info["company"]):
                        stats["skipped_company"] += 1
                        continue
                    min_exp = parse_min_experience(info["exp_text"])
                    if min_exp is not None and min_exp > self.max_req_exp:
                        stats["skipped_experience"] += 1
                        continue

                    if self._apply_via_card(page, context, info):
                        stats["applied_this_run"] += 1
                        stats["total_today"] = self.store.count_today()
                        stats["applied_jobs"].append(f"{info['title']} @ {info['company']}")
                        page.wait_for_timeout(int(random.uniform(self.min_delay, self.max_delay) * 1000))

            if self._stop_all or self.store.count_today() >= self.daily_limit:
                break

        if not stats["stopped_reason"]:
            stats["stopped_reason"] = "daily_limit_reached" if self.store.count_today() >= self.daily_limit else "completed"
        return stats

"""
NaukriGulf Profile Auto-Updater
===============================
Automates daily profile refresh and Easy Apply job submissions on NaukriGulf.com.

Usage:
    python update_profile.py --login          # Open browser window once so you can sign in & save session
    python update_profile.py --visible        # Run visibly (default on NaukriGulf)
    python update_profile.py --dry-run        # Inspect session & candidate jobs without applying
    python update_profile.py --apply-only     # Only run job auto-apply
    python update_profile.py --once-daily     # Skip if already succeeded today
"""

import argparse
import json
import logging
import os
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from auto_apply import NaukriGulfJobApplier

BASE_DIR = Path(__file__).parent.resolve()
LOG_DIR = BASE_DIR / "logs"
SCREENSHOTS_DIR = BASE_DIR / "screenshots"
LOG_DIR.mkdir(exist_ok=True)
SCREENSHOTS_DIR.mkdir(exist_ok=True)

load_dotenv(BASE_DIR / ".env")

DEFAULT_LOCAL_DATA_DIR = Path(r"C:\Users\green zone\naukrigulf-profile-updater")
_data_dir_env = os.getenv("NAUKRIGULF_DATA_DIR", "").strip().strip('"').strip("'")
DATA_DIR = (
    Path(_data_dir_env).resolve()
    if _data_dir_env
    else (DEFAULT_LOCAL_DATA_DIR if (sys.platform == "win32" and DEFAULT_LOCAL_DATA_DIR.exists()) else BASE_DIR)
)
STATE_FILE = DATA_DIR / ".state.json"
PROFILE_DIR = DATA_DIR / ".browser-profile"
LOCK_FILE = DATA_DIR / ".updater.lock"
_lock_fh = None

EMAIL = os.getenv("NAUKRIGULF_EMAIL", "").strip()
PASSWORD = os.getenv("NAUKRIGULF_PASSWORD", "").strip()
HEADLESS_ENV = os.getenv("HEADLESS", "false").lower() == "true"
ACTION_DELAY_MS = int(os.getenv("ACTION_DELAY_MS", "1500"))
HEADLINE_A = os.getenv("HEADLINE_VARIANT_A", "").strip()
HEADLINE_B = os.getenv("HEADLINE_VARIANT_B", "").strip()
RESUME_PATH_ENV = os.getenv("RESUME_PATH", "").strip().strip('"').strip("'")
MAX_RETRIES_ENV = int(os.getenv("MAX_RETRIES", "2"))
RETRY_DELAY_SEC_ENV = int(os.getenv("RETRY_DELAY_SEC", "15"))
ONCE_PER_DAY_ENV = os.getenv("ONCE_PER_DAY", "true").lower() == "true"
AUTO_APPLY_ENABLED_ENV = os.getenv("AUTO_APPLY_ENABLED", "true").lower() == "true"
SEND_NOTIFICATIONS = os.getenv("SEND_NOTIFICATIONS", "true").lower() == "true"

NAUKRIGULF_HOME_URL = "https://www.naukrigulf.com/"
NAUKRIGULF_LOGIN_URL = "https://www.naukrigulf.com/jobseeker/login"

log_file = LOG_DIR / f"naukrigulf_{datetime.now().strftime('%Y%m')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(log_file, encoding="utf-8")],
)
log = logging.getLogger("naukrigulf-updater")


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {"last_variant": "B", "last_run": None, "last_status": "NONE"}


def save_state(state: dict):
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as exc:
        log.warning(f"Could not save state: {exc}")


def already_succeeded_today(state: dict, today_str: str | None = None) -> bool:
    today = today_str or datetime.now().date().isoformat()
    last_success_date = state.get("last_success_date")
    if last_success_date:
        return last_success_date == today
    if state.get("last_status") == "SUCCESS":
        return str(state.get("last_run") or "").startswith(today)
    return False


def set_system_awake(keep_awake: bool):
    """Prevents Windows idle sleep while a live run executes."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        flags = 0x80000001 if keep_awake else 0x80000000
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def acquire_run_lock() -> bool:
    global _lock_fh
    try:
        _lock_fh = open(LOCK_FILE, "a+", encoding="utf-8")
        if sys.platform == "win32":
            import msvcrt
            _lock_fh.seek(0)
            msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_fh.seek(0)
        _lock_fh.truncate()
        _lock_fh.write(str(os.getpid()))
        _lock_fh.flush()
        return True
    except OSError:
        try:
            if _lock_fh:
                _lock_fh.close()
        except Exception:
            pass
        _lock_fh = None
        return False


def release_run_lock():
    global _lock_fh
    if not _lock_fh:
        return
    try:
        if sys.platform == "win32":
            import msvcrt
            _lock_fh.seek(0)
            msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        _lock_fh.close()
    except Exception:
        pass
    _lock_fh = None


def clean_old_artifacts(days: int = 14):
    cutoff = datetime.now() - timedelta(days=days)
    for f in SCREENSHOTS_DIR.glob("*.*"):
        if f.is_file() and f.suffix.lower() in (".png", ".html"):
            if datetime.fromtimestamp(f.stat().st_mtime) < cutoff:
                f.unlink(missing_ok=True)


def get_browser_channel() -> str | None:
    if sys.platform != "win32":
        return None
    chrome_paths = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")),
    ]
    return "chrome" if any(p.exists() for p in chrome_paths) else None


def send_windows_notification(title: str, message: str):
    if not SEND_NOTIFICATIONS or sys.platform != "win32":
        return
    try:
        t_esc = title.replace("'", "''")
        m_esc = message.replace("'", "''")
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            f"$n = $x.GetElementsByTagName('text'); $n.Item(0).AppendChild($x.CreateTextNode('{t_esc}')) > $null; "
            f"$n.Item(1).AppendChild($x.CreateTextNode('{m_esc}')) > $null; "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('NaukriGulf Updater').Show([Windows.UI.Notifications.ToastNotification]::new($x));"
        )
        subprocess.run(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], capture_output=True, timeout=5)
    except Exception:
        pass


class NaukriGulfUpdater:
    def __init__(self, headless: bool = False, dry_run: bool = False,
                 login_only: bool = False, skip_resume: bool = False,
                 skip_headline: bool = False, skip_apply: bool = False,
                 apply_only: bool = False, apply_limit: int | None = None):
        self.headless = headless
        self.dry_run = dry_run
        self.login_only = login_only
        self.apply_only = apply_only
        self.skip_resume = True if apply_only else skip_resume
        self.skip_headline = True if apply_only else skip_headline
        self.skip_apply = skip_apply
        self.apply_limit = apply_limit
        self.resume_path = RESUME_PATH_ENV
        self.stop_retries = False
        self.apply_completed = False
        self.profile_completed = False
        self.apply_stats = None

    def _launch_context(self, pw):
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        args = ["--window-size=1366,768", "--disable-extensions"]
        if not self.headless:
            args.append("--start-maximized")
        kwargs = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": self.headless,
            "args": args,
            "viewport": {"width": 1366, "height": 768},
        }
        channel = get_browser_channel()
        if channel:
            kwargs["channel"] = channel
        return pw.chromium.launch_persistent_context(**kwargs)

    def _is_logged_in(self, page) -> bool:
        try:
            url = page.url.lower()
            if "/login" in url:
                return False
            if page.locator("#loginPageLoginEmail").count() > 0 and page.locator("#loginPageLoginEmail").first.is_visible():
                return False
            body = (page.locator("body").inner_text(timeout=3000) or "").lower()
            if "logout" in body or "my profile" in body or "view profile" in body or "mnj" in url:
                return True
            return page.locator("a[href*='profile'], a[href*='mnj']").count() > 0
        except Exception:
            return False

    def _ensure_login(self, page) -> bool:
        if not self.login_only:
            page.goto(NAUKRIGULF_HOME_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            if self._is_logged_in(page):
                log.info("Existing NaukriGulf session active.")
                return True
            login_link = page.locator("a[href*='/jobseeker/login']").first
            if login_link.count() > 0 and login_link.is_visible():
                login_link.click()
                page.wait_for_timeout(3000)
            else:
                page.goto(NAUKRIGULF_LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)
        else:
            page.goto(NAUKRIGULF_LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)

        if EMAIL and page.locator("#loginPageLoginEmail").count() > 0:
            page.locator("#loginPageLoginEmail").first.fill(EMAIL)

        if not self.login_only and EMAIL and PASSWORD and page.locator("#loginPassword").count() > 0:
            log.info("Signing into NaukriGulf with .env credentials...")
            page.locator("#loginPassword").first.fill(PASSWORD)
            page.locator("#loginPageLoginSubmit").first.click()
            page.wait_for_timeout(5000)
            if self._is_logged_in(page):
                log.info("NaukriGulf login succeeded.")
                return True

        if self.headless:
            log.error("NaukriGulf session is not authenticated. Run `python update_profile.py --login` once to sign in.")
            self.stop_retries = True
            return False

        log.info("Waiting up to 180s for you to sign into NaukriGulf in the opened Chrome window...")
        deadline = time.time() + 180
        while time.time() < deadline:
            page.wait_for_timeout(2000)
            if self._is_logged_in(page):
                log.info("NaukriGulf session saved to .browser-profile.")
                return True
        log.error("Login timed out after 180s.")
        self.stop_retries = True
        return False

    def _open_profile(self, page) -> bool:
        for url in ("https://www.naukrigulf.com/jobseeker/profile", "https://www.naukrigulf.com/mnj/profile"):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(3000)
                if "/login" not in page.url.lower() and "404" not in (page.title() or "").lower():
                    log.info(f"Opened profile page: {page.url}")
                    return True
            except Exception:
                continue
        return False

    def _refresh_profile(self, page) -> bool:
        if self.skip_resume and self.skip_headline:
            return True
        if not self._open_profile(page):
            log.warning("Could not navigate to profile page automatically; continuing to auto-apply.")
            return False

        if self.dry_run:
            log.info(f"[DRY RUN] Verified profile access at {page.url}")
            return True

        updated = False
        if not self.skip_resume and self.resume_path and Path(self.resume_path).exists():
            file_inputs = page.locator("input[type='file']")
            if file_inputs.count() > 0:
                try:
                    file_inputs.first.set_input_files(self.resume_path)
                    page.wait_for_timeout(4000)
                    log.info(f"Uploaded resume: {Path(self.resume_path).name}")
                    updated = True
                except Exception as exc:
                    log.warning(f"Resume upload attempt failed: {exc}")

        # Toggle headline if edit input/trigger is present
        if not self.skip_headline:
            state = load_state()
            use_a = state.get("last_variant", "B") == "B"
            chosen = (HEADLINE_A if use_a else HEADLINE_B) or HEADLINE_A
            if chosen:
                try:
                    for btn_sel in ("[class*='headline'] [class*='edit']", "a:has-text('Edit')"):
                        if page.locator(btn_sel).count() > 0 and page.locator(btn_sel).first.is_visible():
                            page.locator(btn_sel).first.click()
                            page.wait_for_timeout(1200)
                            break
                    ta = page.locator("textarea[id*='headline'], textarea[name*='headline'], input[id*='headline']")
                    if ta.count() > 0 and ta.first.is_visible():
                        ta.first.fill(chosen[:250])
                        save_btn = page.locator("button:has-text('Save')")
                        if save_btn.count() > 0:
                            save_btn.first.click()
                            page.wait_for_timeout(2000)
                            state["last_variant"] = "A" if use_a else "B"
                            save_state(state)
                            log.info("Updated NaukriGulf headline.")
                            updated = True
                except Exception as exc:
                    log.warning(f"Headline update skipped: {exc}")

        return updated

    def execute_single_attempt(self, attempt_num: int = 1) -> bool:
        log.info("=" * 60)
        log.info(f"NaukriGulf Updater starting (Attempt {attempt_num})")
        log.info(f"  Headless : {self.headless}")
        log.info(f"  Dry Run  : {self.dry_run}")
        log.info("=" * 60)

        with sync_playwright() as pw:
            context = self._launch_context(pw)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                if not self._ensure_login(page):
                    return False
                if self.login_only:
                    return True

                if not self.apply_only:
                    self.profile_completed = self._refresh_profile(page)

                should_apply = (AUTO_APPLY_ENABLED_ENV or self.apply_only) and not self.skip_apply
                if should_apply:
                    applier = NaukriGulfJobApplier(base_dir=DATA_DIR, logger=log, dry_run=self.dry_run, daily_limit=self.apply_limit)
                    self.apply_stats = applier.run(page, context)
                    self.apply_completed = True

                ok = (self.profile_completed if not self.apply_only else True) or self.apply_completed
                if ok and not self.dry_run:
                    state = load_state()
                    now = datetime.now()
                    state["last_run"] = now.isoformat()
                    if not self.apply_only:
                        state["last_success_date"] = now.date().isoformat()
                    state["last_status"] = "SUCCESS"
                    save_state(state)
                return ok
            finally:
                try:
                    context.close()
                except Exception:
                    pass


def run_production(args) -> bool:
    if not acquire_run_lock():
        log.info("Another NaukriGulf updater instance is already running; skipping.")
        return True
    try:
        set_system_awake(True)
        clean_old_artifacts(days=14)
        if not args.login and (args.once_daily or ONCE_PER_DAY_ENV) and not args.force and not args.dry_run and not args.apply_only:
            state = load_state()
            if already_succeeded_today(state):
                today = datetime.now().date().isoformat()
                log.info(f"Already completed a successful NaukriGulf run today ({today}); skipping duplicate.")
                return True

        headless = (HEADLESS_ENV or args.headless) and not args.visible and not args.login
        updater = NaukriGulfUpdater(
            headless=headless,
            dry_run=args.dry_run,
            login_only=args.login,
            skip_resume=args.skip_resume,
            skip_headline=args.skip_headline,
            skip_apply=args.skip_apply,
            apply_only=args.apply_only,
            apply_limit=args.apply_limit,
        )
        max_retries = 1 if args.login else (args.retries or MAX_RETRIES_ENV)
        delay = RETRY_DELAY_SEC_ENV
        for attempt in range(1, max_retries + 1):
            if updater.execute_single_attempt(attempt):
                if not args.dry_run and not args.login:
                    applied = (updater.apply_stats or {}).get("applied_this_run", 0)
                    send_windows_notification("NaukriGulf Updater", f"Completed! Applied to {applied} Easy Apply job(s).")
                return True
            if updater.stop_retries or attempt >= max_retries:
                break
            time.sleep(delay)
            delay *= 2
        return False
    finally:
        set_system_awake(False)
        release_run_lock()


def parse_args():
    p = argparse.ArgumentParser(description="NaukriGulf Profile & Easy Apply Automator")
    p.add_argument("--login", action="store_true", help="Open Chrome window to sign in & save session")
    p.add_argument("--visible", action="store_true", help="Run with visible browser")
    p.add_argument("--headless", action="store_true", help="Force headless mode")
    p.add_argument("--dry-run", action="store_true", help="Inspect without applying")
    p.add_argument("--skip-resume", action="store_true")
    p.add_argument("--skip-headline", action="store_true")
    p.add_argument("--skip-apply", action="store_true")
    p.add_argument("--apply-only", action="store_true")
    p.add_argument("--apply-limit", type=int, default=None)
    p.add_argument("--retries", type=int, default=None)
    p.add_argument("--once-daily", action="store_true")
    p.add_argument("--force", action="store_true")
    return p.parse_args()


if __name__ == "__main__":
    sys.exit(0 if run_production(parse_args()) else 1)

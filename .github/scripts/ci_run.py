"""Cross-platform helper steps for NaukriGulf GitHub Actions workflow."""

import hashlib
import json
import os
import pathlib
import subprocess
import sys


def get_venv_python() -> pathlib.Path:
    is_win = os.name == "nt"
    return pathlib.Path(".venv") / ("Scripts/python.exe" if is_win else "bin/python")


def step_setup():
    req_path = pathlib.Path("requirements.txt")
    req_hash = hashlib.sha256(req_path.read_bytes()).hexdigest()
    venv_dir = pathlib.Path(".venv")
    venv_py = get_venv_python()
    stamp_file = venv_dir / ".deps_sha256"

    if not venv_py.exists():
        subprocess.check_call([sys.executable, "-m", "venv", str(venv_dir)])

    installed_hash = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.exists() else ""
    if installed_hash != req_hash:
        subprocess.check_call([str(venv_py), "-m", "pip", "install", "--upgrade", "pip"])
        subprocess.check_call([str(venv_py), "-m", "pip", "install", "-r", str(req_path)])
        subprocess.check_call([str(venv_py), "-m", "playwright", "install", "chromium"])
        stamp_file.write_text(req_hash, encoding="utf-8")


def step_env():
    def q(val: str) -> str:
        return json.dumps(val or "")

    email = os.environ.get("NAUKRIGULF_EMAIL", "")
    pwd = os.environ.get("NAUKRIGULF_PASSWORD", "")
    lines = [
        f"NAUKRIGULF_EMAIL={q(email)}",
        f"NAUKRIGULF_PASSWORD={q(pwd)}",
        'RESUME_PATH="./Akshat_Jindal_Business_and_Product_Analyst_Resume.pdf"',
        'HEADLINE_VARIANT_A="Business Analyst & AI Solutions Lead | 3 Yrs | LLMs, Agentic AI, Python, SQL, PRDs | Immediate Joiner"',
        'HEADLINE_VARIANT_B="Business Analyst & AI Solutions Lead | 3 Yrs | LLMs, Agentic AI, Python, SQL, PRDs | Immediate Joiner."',
        "HEADLESS=false",
        "ACTION_DELAY_MS=1500",
        "MAX_RETRIES=2",
        "RETRY_DELAY_SEC=15",
        "ONCE_PER_DAY=true",
        "SEND_NOTIFICATIONS=false",
        "AUTO_APPLY_ENABLED=true",
        "AUTO_APPLY_DAILY_LIMIT=40",
        "AUTO_APPLY_SEARCH_PAGES=4",
        "AUTO_APPLY_MAX_REQ_EXP=5",
        'AUTO_APPLY_KEYWORDS="Product Analyst,Associate Product Manager,Product Owner,Technical Business Analyst,Business Analyst,Forward Deployed Engineer,AI Engineer"',
        'AUTO_APPLY_LOCATIONS="UAE,Dubai,Abu Dhabi,Saudi Arabia,Qatar"',
        "AUTO_APPLY_MIN_DELAY_SEC=4",
        "AUTO_APPLY_MAX_DELAY_SEC=9",
    ]
    pathlib.Path(".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def step_run():
    venv_py = get_venv_python()
    cmd = [str(venv_py), "update_profile.py", "--visible", "--retries", "2", "--once-daily"]
    if os.environ.get("DRY_RUN_INPUT", "").lower() == "true":
        cmd.append("--dry-run")
    if os.environ.get("FORCE_INPUT", "").lower() == "true":
        cmd.append("--force")
    raise SystemExit(subprocess.call(cmd))


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "setup":
        step_setup()
    elif action == "env":
        step_env()
    elif action == "run":
        step_run()
    else:
        raise SystemExit(f"Unknown action: {action!r}")

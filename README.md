# NaukriGulf Profile Updater & Auto-Apply

Automates daily profile refreshes and Easy Apply submissions on **NaukriGulf.com** for GCC/UAE Product Analyst, Business Analyst, and AI Solutions roles.

## Quick Start

1. Sign in once using an isolated Chrome session (saved to `.browser-profile/`):
   ```powershell
   cd "C:\Users\green zone\naukrigulf-profile-updater"
   .\.venv\Scripts\python.exe update_profile.py --login
   ```
2. Run a dry run or live update:
   ```powershell
   .\.venv\Scripts\python.exe update_profile.py --dry-run --visible
   .\.venv\Scripts\python.exe update_profile.py --visible
   ```

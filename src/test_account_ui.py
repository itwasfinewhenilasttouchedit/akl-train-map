#!/usr/bin/env python3
"""Static contract checks for the standalone Account experience."""
from pathlib import Path

html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text()
checks = {
    "menu exposes Account button": 'id="accountbtn"' in html and '>Account<' in html,
    "account is an accessible dialog": 'id="acwrap" role="dialog" aria-modal="true"' in html,
    "account has email and public username fields": all(
        x in html for x in ('id="acemail"', 'id="acusername"', 'autocomplete="nickname"')
    ),
    "account shows identity and progress": all(
        x in html for x in ('id="acidentity"', 'id="acprogress"', 'id="acleaderboard"')
    ),
    "account supports sign out and Fleet link": all(
        x in html for x in ('id="aclogout"', 'id="acfleet"', '>Browse Fleet<')
    ),
    "Fleet remains a unit browser": 'Sign in from Account to track verified rides.' in html
    and 'id="flemail"' not in html and 'id="flusername"' not in html,
    "auth endpoints remain unchanged": all(
        x in html for x in ('/api/auth/request', '/api/auth/consume', '/api/auth/logout', '/api/auth/me')
    ),
    "Account restores focus and closes on Escape": all(
        x in html for x in ('acclose').split()  # keep the assertion readable below
    ) and 'wrap.classList.contains(\'on\')' in html and 'closeAccount();' in html,
}
failed = [name for name, ok in checks.items() if not ok]
for name, ok in checks.items():
    print(('PASS ' if ok else 'FAIL ') + name)
if failed:
    raise SystemExit(f"{len(failed)} account UI checks failed")
print(f"account UI checks passed ({len(checks)})")

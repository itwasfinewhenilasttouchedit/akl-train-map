#!/usr/bin/env python3
"""Source-level checks for the decorative fish crown."""
from pathlib import Path

html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text()
assert '<span id="brand" aria-hidden="true">' in html
assert 'fill="#e8c54a" d="M20 0h1v1h1V0h1v1h1V0h1v2h-5z"' in html
assert 'viewBox="0 0 32 10" width="38" height="12"' in html
print("brand crown checks passed")

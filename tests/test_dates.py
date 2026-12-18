import re
from datetime import date, datetime
from pathlib import Path

from keel_finance import dates

APP = Path(__file__).resolve().parent.parent / "src" / "keel_finance"


def test_formats_without_leading_zeros():
    assert dates.day(date(2026, 12, 5)) == "Dec 5"
    assert dates.day_year(date(2026, 1, 9)) == "Jan 9, 2026"
    assert dates.clock(datetime(2026, 1, 9, 8, 5)) == "8:05 AM"
    assert dates.clock(datetime(2026, 1, 9, 0, 30)) == "12:30 AM"
    assert dates.clock(datetime(2026, 1, 9, 12, 0)) == "12:00 PM"
    assert dates.clock(datetime(2026, 1, 9, 21, 15)) == "9:15 PM"


def test_no_platform_specific_strftime_codes():
    # "%-d" and friends crash on Windows. Use keel_finance.dates instead.
    found = [f"{p.relative_to(APP)}:{n}" for p in APP.rglob("*") if p.suffix in (".py", ".html")
             for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
             if re.search(r"(?<!\{)%-[a-zA-Z]", line) and "vendor" not in p.parts and p.name != "dates.py"]
    assert not found, found

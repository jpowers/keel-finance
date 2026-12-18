"""Date formats without leading zeros ("Dec 5", "8:15 PM").

strftime's "%-d" and "%-I" work on macOS and Linux but raise ValueError on Windows, so build the
unpadded parts by hand. tests/test_dates.py fails if "%-" shows up anywhere in the app again.
"""

from __future__ import annotations

from datetime import date, datetime


def day(d: date) -> str:
    """Dec 5"""
    return f"{d:%b} {d.day}"


def day_year(d: date) -> str:
    """Dec 5, 2026"""
    return f"{d:%b} {d.day}, {d.year}"


def clock(dt: datetime) -> str:
    """8:15 PM"""
    return f"{dt.hour % 12 or 12}:{dt:%M %p}"

"""Source-agnostic parsed statement format.

Every data source (CSV, OFX/QFX, and later Plaid) produces a ParsedStatement;
`store.save_statement` is the only code that writes it to the database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass
class ParsedTxn:
    date: date
    amount: float            # negative = money out
    description: str
    external_id: str | None = None  # FITID (OFX) / transaction_id (Plaid): stable across re-imports
    bank_category: str | None = None
    pending: bool = False    # bank sync: authorized but not posted yet


@dataclass
class ParsedHolding:
    symbol: str | None
    name: str | None
    quantity: float | None
    price: float | None
    value: float | None
    cost_basis: float | None = None


@dataclass
class ParsedStatement:
    kind: str                                  # csv | ofx | holdings_csv | simplefin
    transactions: list[ParsedTxn] = field(default_factory=list)
    holdings: list[ParsedHolding] = field(default_factory=list)
    holdings_as_of: date | None = None
    balance: float | None = None
    balance_as_of: date | None = None
    account_type_hint: str | None = None       # e.g. OFX tells us it's a credit card
    warnings: list[str] = field(default_factory=list)


class ImportError_(ValueError):
    """Raised when a file can't be understood. Message is shown to the user."""


_DATE_FORMATS = ["%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%Y/%m/%d", "%m-%d-%Y", "%m-%d-%y",
                 "%b %d, %Y", "%d %b %Y", "%B %d, %Y", "%Y%m%d"]


def parse_date(value: str) -> date:
    v = value.strip()
    v = re.sub(r"[T ]\d{1,2}:\d{2}.*$", "", v)  # drop a time component
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognized date: {value!r}")


def parse_amount(value: str) -> float | None:
    """'$1,234.56' -> 1234.56, '(12.00)' -> -12.0, '12.00 CR' -> 12.0, '12.00 DR' -> -12.0, '' -> None"""
    v = value.strip().replace("$", "").replace(",", "").replace("−", "-").strip()
    if not v or v in ("-", "--"):
        return None
    sign = 1.0
    if v.startswith("(") and v.endswith(")"):
        sign, v = -1.0, v[1:-1]
    upper = v.upper()
    if upper.endswith("CR"):
        v = v[:-2]
    elif upper.endswith("DR"):
        sign, v = -sign, v[:-2]
    if v.startswith("+"):
        v = v[1:]
    return sign * float(v.strip())

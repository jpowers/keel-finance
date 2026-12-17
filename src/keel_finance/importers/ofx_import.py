"""OFX / QFX parser (the "Quicken" / "Money" download most banks still offer).

Handles both SGML-style OFX 1.x (unclosed tags) and XML OFX 2.x, for bank,
credit card, and investment statements. No external dependency.
"""

from __future__ import annotations

import re
from datetime import date

from .base import ImportError_, ParsedHolding, ParsedStatement, ParsedTxn, parse_amount


def _tag(block: str, name: str) -> str | None:
    m = re.search(rf"<{name}>([^<\r\n]*)", block, re.I)
    return m.group(1).strip() if m else None


def _blocks(text: str, name: str) -> list[str]:
    # Works for SGML too: aggregate tags (STMTTRN, POSSTOCK...) are always closed.
    return re.findall(rf"<{name}>(.*?)</{name}>", text, re.I | re.S)


def _ofx_date(value: str | None) -> date | None:
    if not value:
        return None
    m = re.match(r"(\d{4})(\d{2})(\d{2})", value)
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def parse_ofx(data: bytes) -> ParsedStatement:
    text = data.decode("utf-8", errors="replace")
    if "<OFX>" not in text.upper():
        raise ImportError_("This doesn't look like an OFX/QFX file.")
    upper = text.upper()
    stmt = ParsedStatement(kind="ofx")
    if "<CCSTMTRS>" in upper:
        stmt.account_type_hint = "credit_card"
    elif "<INVSTMTRS>" in upper:
        stmt.account_type_hint = "investment"
    else:
        acct_type = (_tag(text, "ACCTTYPE") or "").lower()
        stmt.account_type_hint = {"checking": "checking", "savings": "savings", "moneymrkt": "savings",
                                  "creditline": "credit_card"}.get(acct_type, "checking")

    for blk in _blocks(text, "STMTTRN"):
        d = _ofx_date(_tag(blk, "DTPOSTED")) or _ofx_date(_tag(blk, "DTUSER"))
        amt = parse_amount(_tag(blk, "TRNAMT") or "")
        if d is None or amt is None:
            continue
        name = _tag(blk, "NAME") or ""
        memo = _tag(blk, "MEMO") or ""
        desc = name if not memo or memo.upper() in name.upper() else f"{name} {memo}".strip()
        stmt.transactions.append(ParsedTxn(date=d, amount=round(amt, 2), description=_unescape(desc) or "(no description)",
                                           external_id=_tag(blk, "FITID")))

    for bal_tag in ("LEDGERBAL", "AVAILBAL"):
        blks = _blocks(text, bal_tag)
        if blks:
            stmt.balance = parse_amount(_tag(blks[0], "BALAMT") or "")
            stmt.balance_as_of = _ofx_date(_tag(blks[0], "DTASOF"))
            break

    if stmt.account_type_hint == "investment":
        _parse_positions(text, stmt)

    if not stmt.transactions and not stmt.holdings and stmt.balance is None:
        raise ImportError_("No transactions, balances, or positions found in the OFX file.")
    return stmt


def _parse_positions(text: str, stmt: ParsedStatement) -> None:
    secinfo: dict[str, tuple[str | None, str | None]] = {}
    for kind in ("STOCKINFO", "MFINFO", "OPTINFO", "DEBTINFO", "OTHERINFO"):
        for blk in _blocks(text, kind):
            uid = _tag(blk, "UNIQUEID")
            if uid:
                secinfo[uid] = (_tag(blk, "TICKER"), _unescape(_tag(blk, "SECNAME") or ""))
    for kind in ("POSSTOCK", "POSMF", "POSOPT", "POSDEBT", "POSOTHER"):
        for blk in _blocks(text, kind):
            uid = _tag(blk, "UNIQUEID")
            ticker, name = secinfo.get(uid or "", (None, None))
            value = parse_amount(_tag(blk, "MKTVAL") or "")
            if value is None:
                continue
            stmt.holdings.append(ParsedHolding(symbol=ticker or uid, name=name, quantity=parse_amount(_tag(blk, "UNITS") or ""),
                                               price=parse_amount(_tag(blk, "UNITPRICE") or ""), value=value))
    cash = _tag(text, "AVAILCASH")
    if cash and (c := parse_amount(cash)):
        stmt.holdings.append(ParsedHolding(symbol="CASH", name="Cash", quantity=None, price=None, value=c))
    stmt.holdings_as_of = _ofx_date(_tag(text, "DTASOF")) or date.today()


def _unescape(s: str) -> str:
    return s.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").strip()

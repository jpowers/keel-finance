"""CSV importer that auto-detects the column layout used by most US banks and card issuers.

Handles: a single signed Amount column; separate Debit/Credit columns; positive
amounts with a Debit/Credit "Type" column; preamble lines before the header; and
brokerage position exports (Symbol / Quantity / Value), which become holdings.
"""

from __future__ import annotations

import csv
import io
from datetime import date

from .base import ImportError_, ParsedHolding, ParsedStatement, ParsedTxn, parse_amount, parse_date

DATE_COLS = ["transaction date", "trans. date", "trans date", "date", "posted date", "post date",
             "posting date", "settlement date", "run date"]
DESC_COLS = ["description", "transaction description", "payee", "merchant", "name", "details",
             "original description", "memo", "action"]
AMOUNT_COLS = ["amount", "transaction amount", "amount (usd)", "net amount"]
DEBIT_COLS = ["debit", "debits", "withdrawal", "withdrawals", "withdrawal amount", "amount debit", "charges", "debit amount"]
CREDIT_COLS = ["credit", "credits", "deposit", "deposits", "deposit amount", "amount credit", "payments", "credit amount"]
TYPE_COLS = ["type", "transaction type", "debit/credit", "credit/debit", "cr/dr"]
CATEGORY_COLS = ["category"]

HOLDING_SYMBOL = ["symbol", "ticker"]
HOLDING_QTY = ["quantity", "shares", "qty", "units"]
HOLDING_PRICE = ["price", "last price", "current price", "share price"]
HOLDING_VALUE = ["value", "current value", "market value", "mkt value", "total value"]
HOLDING_NAME = ["description", "name", "security name", "security description", "investment name"]
HOLDING_COST = ["cost basis", "cost basis total", "total cost", "cost"]


def _find(headers: list[str], candidates: list[str]) -> int | None:
    norm = [h.strip().lower() for h in headers]
    for c in candidates:            # exact match, in priority order
        if c in norm:
            return norm.index(c)
    for c in candidates:            # then "contains"
        for i, h in enumerate(norm):
            if c in h:
                return i
    return None


def _header_row(rows: list[list[str]]) -> int:
    for i, row in enumerate(rows[:25]):
        cells = [c.strip().lower() for c in row]
        if _find(cells, DATE_COLS) is not None and (
            _find(cells, AMOUNT_COLS + DEBIT_COLS + CREDIT_COLS) is not None
        ):
            return i
        if _find(cells, HOLDING_SYMBOL) is not None and _find(cells, HOLDING_QTY) is not None:
            return i
    raise ImportError_("Couldn't find a header row with a date and amount column (or a symbol and quantity column).")


def parse_csv(data: bytes, *, account_type: str = "checking", sign_mode: str = "auto") -> ParsedStatement:
    """sign_mode: auto | as_is | flip. Card issuers disagree on whether purchases are + or -."""
    text = data.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        raise ImportError_("The file is empty.")
    h = _header_row(rows)
    headers, body = rows[h], rows[h + 1:]

    if _find(headers, HOLDING_SYMBOL) is not None and _find(headers, HOLDING_QTY) is not None \
            and _find(headers, DATE_COLS) is None:
        return _parse_holdings(headers, body)

    i_date = _find(headers, DATE_COLS)
    i_desc = _find(headers, DESC_COLS)
    i_amt = _find(headers, AMOUNT_COLS)
    i_debit = _find(headers, DEBIT_COLS)
    i_credit = _find(headers, CREDIT_COLS)
    i_type = _find(headers, TYPE_COLS)
    i_cat = _find(headers, CATEGORY_COLS)
    if i_desc is None:
        raise ImportError_(f"Couldn't find a description column. Headers: {', '.join(headers)}")
    if i_amt is None and i_debit is None and i_credit is None:
        raise ImportError_(f"Couldn't find an amount column. Headers: {', '.join(headers)}")
    # If both a single amount and debit/credit pair exist, prefer the pair.
    use_pair = i_debit is not None and i_credit is not None

    stmt = ParsedStatement(kind="csv")
    bad = 0

    def cell(row: list[str], i: int | None) -> str:
        return row[i] if i is not None and i < len(row) else ""

    for row in body:
        try:
            d: date = parse_date(cell(row, i_date))
        except ValueError:
            bad += 1
            continue
        desc = " ".join(cell(row, i_desc).split())
        # Some exports split description and memo; keep memo for matching if it adds info.
        if use_pair:
            debit = parse_amount(cell(row, i_debit)) or 0.0
            credit = parse_amount(cell(row, i_credit)) or 0.0
            amount = abs(credit) - abs(debit)
        else:
            amt = parse_amount(cell(row, i_amt if i_amt is not None else (i_debit if i_debit is not None else i_credit)))
            if amt is None:
                bad += 1
                continue
            if i_amt is None:  # only one of debit/credit present
                amt = -abs(amt) if i_debit is not None else abs(amt)
            if i_type is not None:
                t = cell(row, i_type).strip().lower()
                if t in ("debit", "dr", "withdrawal", "sale", "purchase") and amt > 0:
                    amt = -amt
                elif t in ("credit", "cr", "deposit") and amt < 0:
                    amt = -amt
            amount = amt
        if not desc and amount == 0:
            continue
        stmt.transactions.append(ParsedTxn(date=d, amount=round(amount, 2), description=desc or "(no description)",
                                           bank_category=cell(row, i_cat).strip() or None))
    if bad:
        stmt.warnings.append(f"Skipped {bad} row(s) with an unreadable date or amount.")
    if not stmt.transactions:
        raise ImportError_("No transactions found in the file.")

    _apply_sign_mode(stmt, account_type, sign_mode, single_column=not use_pair and i_type is None)
    return stmt


_PAYMENTISH = ("PAYMENT", "AUTOPAY", "THANK YOU", "CREDIT", "REFUND", "RETURN")


def _apply_sign_mode(stmt: ParsedStatement, account_type: str, sign_mode: str, single_column: bool) -> None:
    flip = sign_mode == "flip"
    if sign_mode == "auto" and single_column and account_type == "credit_card":
        # On a card, most rows are purchases. If most non-payment rows are positive,
        # this issuer exports purchases as positive numbers (e.g. Amex, Discover).
        purchases = [t for t in stmt.transactions if not any(k in t.description.upper() for k in _PAYMENTISH)]
        if purchases and sum(1 for t in purchases if t.amount > 0) / len(purchases) > 0.6:
            flip = True
            stmt.warnings.append("Detected that this card exports purchases as positive amounts; flipped signs.")
    if flip:
        for t in stmt.transactions:
            t.amount = -t.amount


def _parse_holdings(headers: list[str], body: list[list[str]]) -> ParsedStatement:
    idx = {k: _find(headers, c) for k, c in [("sym", HOLDING_SYMBOL), ("qty", HOLDING_QTY), ("price", HOLDING_PRICE),
                                               ("value", HOLDING_VALUE), ("name", HOLDING_NAME), ("cost", HOLDING_COST)]}
    stmt = ParsedStatement(kind="holdings_csv", account_type_hint="investment", holdings_as_of=date.today())

    def num(row: list[str], key: str) -> float | None:
        i = idx[key]
        if i is None or i >= len(row):
            return None
        try:
            return parse_amount(row[i])
        except ValueError:
            return None

    for row in body:
        sym = row[idx["sym"]].strip() if idx["sym"] is not None and idx["sym"] < len(row) else ""
        if not sym or sym.lower().startswith(("total", "account total", "pending")):
            continue
        qty, price, value = num(row, "qty"), num(row, "price"), num(row, "value")
        if value is None and qty is not None and price is not None:
            value = qty * price
        if value is None:
            continue
        name = row[idx["name"]].strip() if idx["name"] is not None and idx["name"] < len(row) else None
        stmt.holdings.append(ParsedHolding(symbol=sym.rstrip("*"), name=name, quantity=qty, price=price,
                                           value=round(value, 2), cost_basis=num(row, "cost")))
    if not stmt.holdings:
        raise ImportError_("Looked like a positions file but no holdings with a value were found.")
    return stmt

"""Rule-based categorization (rules match whole words, case-insensitively).

Order of precedence for a transaction:
  1. a category you set by hand on that transaction (never overwritten)
  2. merchant memory: what you (or Claude) previously chose for this merchant
  3. your custom rules, then the built-in rules (substring match on the description)
  4. simple heuristics (payroll -> Income, card payments -> Transfer)
In investment accounts, anything that isn't a Transfer (money moving in or out of the account)
becomes "Investment activity" or "Dividends & Interest", which never count as spending or income.
Anything left is "uncategorized" and can be sent to Claude from the Transactions page.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass


def rule_regex(pattern: str) -> re.Pattern[str]:
    """Case-insensitive match that won't fire inside a longer word ("RENT" != "CURRENT")."""
    return re.compile(r"(?<![A-Z0-9])" + re.escape(pattern.strip().upper()) + r"(?![A-Z0-9])")

# (case-insensitive substring of raw description, category)
DEFAULT_RULES: list[tuple[str, str]] = [
    # Transfers & card payments: excluded from spending so they aren't double counted.
    ("PAYMENT THANK YOU", "Transfer"), ("AUTOPAY", "Transfer"), ("AUTOMATIC PAYMENT", "Transfer"),
    ("ONLINE TRANSFER", "Transfer"), ("TRANSFER TO", "Transfer"), ("TRANSFER FROM", "Transfer"),
    ("CREDIT CARD PAYMENT", "Transfer"), ("CARDMEMBER SERV", "Transfer"), ("EPAYMENT", "Transfer"),
    ("VANGUARD", "Transfer"), ("FIDELITY", "Transfer"), ("SCHWAB", "Transfer"), ("ROBINHOOD", "Transfer"),
    ("COINBASE", "Transfer"), ("BETTERMENT", "Transfer"), ("WEALTHFRONT", "Transfer"),
    # Income
    ("PAYROLL", "Income"), ("DIRECT DEP", "Income"), ("DIR DEP", "Income"), ("SALARY", "Income"),
    ("INTEREST PAID", "Income"), ("DIVIDEND", "Income"),
    # Housing / utilities
    ("RENT", "Housing"), ("MORTGAGE", "Housing"), ("HOA", "Housing"),
    ("COMCAST", "Utilities"), ("XFINITY", "Utilities"), ("VERIZON", "Utilities"), ("AT&T", "Utilities"),
    ("T-MOBILE", "Utilities"), ("SPECTRUM", "Utilities"), ("ELECTRIC", "Utilities"), ("PG&E", "Utilities"),
    ("CON ED", "Utilities"), ("NATIONAL GRID", "Utilities"), ("WATER", "Utilities"), ("EVERSOURCE", "Utilities"),
    # Groceries
    ("WHOLEFDS", "Groceries"), ("WHOLE FOODS", "Groceries"), ("TRADER JOE", "Groceries"),
    ("SAFEWAY", "Groceries"), ("KROGER", "Groceries"), ("PUBLIX", "Groceries"), ("ALDI", "Groceries"),
    ("WEGMANS", "Groceries"), ("STOP & SHOP", "Groceries"), ("MARKET BASKET", "Groceries"),
    ("HANNAFORD", "Groceries"), ("INSTACART", "Groceries"), ("H-E-B", "Groceries"), ("SPROUTS", "Groceries"),
    # Dining & coffee
    ("DOORDASH", "Dining"), ("UBER EATS", "Dining"), ("GRUBHUB", "Dining"), ("CHIPOTLE", "Dining"),
    ("MCDONALD", "Dining"), ("RESTAURANT", "Dining"), ("PIZZA", "Dining"), ("SWEETGREEN", "Dining"),
    ("TST*", "Dining"), ("PIZZERIA", "Dining"), ("TAVERN", "Dining"), ("TACO", "Dining"), ("TAQUERIA", "Dining"),
    ("GRILL", "Dining"), ("DINER", "Dining"), ("BISTRO", "Dining"), ("SUSHI", "Dining"), ("BURGER", "Dining"),
    ("KITCHEN", "Dining"), ("BBQ", "Dining"), ("BRASSERIE", "Dining"), ("BAKERY", "Dining"), ("CAFE", "Coffee"),
    ("STARBUCKS", "Coffee"), ("DUNKIN", "Coffee"), ("BLUE BOTTLE", "Coffee"), ("PEET", "Coffee"),
    ("COFFEE", "Coffee"),
    # Transportation / auto
    ("UBER", "Transportation"), ("LYFT", "Transportation"), ("SHELL", "Transportation"),
    ("CHEVRON", "Transportation"), ("EXXON", "Transportation"), ("MOBIL", "Transportation"),
    ("SUNOCO", "Transportation"), ("PARKING", "Transportation"), ("MBTA", "Transportation"),
    ("E-ZPASS", "Transportation"), ("EZPASS", "Transportation"), ("MTA", "Transportation"),
    ("JIFFY LUBE", "Auto"), ("AUTOZONE", "Auto"), ("DMV", "Auto"),
    # Subscriptions & entertainment
    ("NETFLIX", "Subscriptions"), ("SPOTIFY", "Subscriptions"), ("HULU", "Subscriptions"),
    ("DISNEY PLUS", "Subscriptions"), ("DISNEY+", "Subscriptions"), ("HBO MAX", "Subscriptions"),
    ("MAX.COM", "Subscriptions"), ("PARAMOUNT+", "Subscriptions"), ("PEACOCK", "Subscriptions"),
    ("YOUTUBE PREMIUM", "Subscriptions"), ("APPLE.COM/BILL", "Subscriptions"), ("ICLOUD", "Subscriptions"),
    ("AUDIBLE", "Subscriptions"), ("NYTIMES", "Subscriptions"), ("PATREON", "Subscriptions"),
    ("ADOBE", "Subscriptions"), ("DROPBOX", "Subscriptions"), ("CHATGPT", "Subscriptions"),
    ("CLAUDE.AI", "Subscriptions"), ("ANTHROPIC", "Subscriptions"), ("PLANET FITNESS", "Subscriptions"),
    ("EQUINOX", "Subscriptions"), ("PELOTON", "Subscriptions"), ("AMAZON PRIME", "Subscriptions"),
    ("PRIME VIDEO", "Subscriptions"),
    ("STEAM", "Entertainment"), ("TICKETMASTER", "Entertainment"), ("AMC ", "Entertainment"),
    ("PLAYSTATION", "Entertainment"), ("XBOX", "Entertainment"), ("NINTENDO", "Entertainment"),
    # Shopping
    ("AMAZON", "Shopping"), ("AMZN", "Shopping"), ("TARGET", "Shopping"), ("WALMART", "Shopping"),
    ("COSTCO", "Shopping"), ("BEST BUY", "Shopping"), ("ETSY", "Shopping"), ("EBAY", "Shopping"),
    ("HOME DEPOT", "Home"), ("LOWE'S", "Home"), ("LOWES", "Home"), ("IKEA", "Home"), ("WAYFAIR", "Home"),
    # Travel
    ("AIRLINES", "Travel"), ("DELTA AIR", "Travel"), ("UNITED AIR", "Travel"), ("JETBLUE", "Travel"),
    ("SOUTHWEST", "Travel"), ("AMERICAN AIR", "Travel"), ("AIRBNB", "Travel"), ("MARRIOTT", "Travel"),
    ("HILTON", "Travel"), ("HYATT", "Travel"), ("EXPEDIA", "Travel"), ("HOTEL", "Travel"),
    # Health / insurance / personal
    ("CVS", "Health"), ("WALGREENS", "Health"), ("PHARMACY", "Health"), ("DENTAL", "Health"),
    ("MEDICAL", "Health"), ("HOSPITAL", "Health"),
    ("GEICO", "Insurance"), ("PROGRESSIVE", "Insurance"), ("STATE FARM", "Insurance"),
    ("ALLSTATE", "Insurance"), ("LEMONADE", "Insurance"),
    ("SALON", "Personal Care"), ("BARBER", "Personal Care"), ("HAIR", "Personal Care"), ("SPA", "Personal Care"), ("SEPHORA", "Personal Care"),
    ("CHEWY", "Pets"), ("PETCO", "Pets"), ("PETSMART", "Pets"),
    # Fees
    ("INTEREST CHARGE", "Fees & Interest"), ("LATE FEE", "Fees & Interest"),
    ("OVERDRAFT", "Fees & Interest"), ("FOREIGN TRANSACTION FEE", "Fees & Interest"),
    ("ANNUAL FEE", "Fees & Interest"), ("SERVICE FEE", "Fees & Interest"), ("MAINTENANCE FEE", "Fees & Interest"),
    ("ATM FEE", "Fees & Interest"),
    ("ATM WITHDRAWAL", "Cash & ATM"), ("CASH WITHDRAWAL", "Cash & ATM"),
    ("IRS", "Taxes"), ("TAX PAYMENT", "Taxes"),
]


INVESTMENT_ACTIVITY = "Investment activity"
DIVIDENDS = "Dividends & Interest"
_RETURNS_RE = re.compile(r"\b(DIVIDENDS?|DIV|INTEREST|INT|CAP(ITAL)? GAINS?|DISTRIBUTION)\b")  # INT: "BANK INT" (Schwab sweep)
_REINVEST_RE = re.compile(r"\bREINVEST")


# Money moving into or out of the account (contributions, withdrawals), as brokerages word it.
_MOVE_RE = re.compile(r"\b(TRANSFERS?|EFT|ACH|WIRE|CONTRIBUTIONS?|DEPOSIT|WITHDRAWAL|JOURNAL(ED)?|ROLLOVER|MONEYLINK)\b")


def investment_category(description: str, amount: float) -> tuple[str, str]:
    """Category for a transaction inside an investment account. Uses the wording only: the regular
    rules would call anything mentioning "Schwab" or "Fidelity" a transfer."""
    desc = description.upper()
    if _REINVEST_RE.search(desc):
        return INVESTMENT_ACTIVITY, "rule"
    if amount > 0 and _RETURNS_RE.search(desc):
        return DIVIDENDS, "rule"
    if _MOVE_RE.search(desc):
        return "Transfer", "rule"
    return INVESTMENT_ACTIVITY, "rule"


@dataclass
class Categorizer:
    """Loads rules + merchant memory once, then categorizes many transactions fast."""

    merchant_memory: dict[str, str]
    rules: list[tuple[re.Pattern[str], str]]  # user rules first, then defaults; longest pattern first within each

    @classmethod
    def load(cls, conn: sqlite3.Connection) -> "Categorizer":
        memory = {r["merchant"]: r["category"] for r in conn.execute("SELECT merchant, category FROM merchant_categories")}
        rows = conn.execute("SELECT pattern, category, source FROM rules").fetchall()
        user = sorted([(r["pattern"].upper(), r["category"]) for r in rows if r["source"] == "user"], key=lambda r: -len(r[0]))
        default = sorted([(r["pattern"].upper(), r["category"]) for r in rows if r["source"] != "user"], key=lambda r: -len(r[0]))
        return cls(memory, [(rule_regex(p), c) for p, c in user + default])

    def categorize(self, description: str, merchant: str, amount: float,
                   account_type: str | None = None) -> tuple[str | None, str]:
        """Return (category, source). category is None when nothing matched."""
        if account_type == "investment":
            return investment_category(description, amount)
        return self._categorize(description, merchant, amount)

    def _categorize(self, description: str, merchant: str, amount: float) -> tuple[str | None, str]:
        if merchant in self.merchant_memory:
            return self.merchant_memory[merchant], "learned"
        desc = description.upper()
        for pattern, category in self.rules:
            if pattern.search(desc):
                # Guard against obviously wrong directions, e.g. a refund from a store isn't income,
                # and a "Rent" rule shouldn't fire on incoming money.
                if category == "Income" and amount < 0:
                    continue
                return category, "rule"
        if amount > 0 and any(k in desc for k in ("DEPOSIT", "ZELLE FROM", "VENMO CASHOUT")):
            return "Income", "heuristic"
        return None, "none"


def recategorize_all(conn: sqlite3.Connection, only_uncategorized: bool = False, account_id: int | None = None) -> int:
    """Re-run rules over stored transactions. Manual choices are never touched."""
    cat = Categorizer.load(conn)
    where, params = "t.category_source != 'manual'", []
    if only_uncategorized:
        where += " AND t.category IS NULL"
    if account_id is not None:
        where += " AND t.account_id = ?"
        params.append(account_id)
    rows = conn.execute(
        f"""SELECT t.id, t.description, t.merchant, t.amount, t.category, t.category_source, a.type AS account_type
            FROM transactions t JOIN accounts a ON a.id = t.account_id WHERE {where}""", params).fetchall()
    changed = 0
    for r in rows:
        category, source = cat.categorize(r["description"], r["merchant"], r["amount"], r["account_type"])
        if category is None and r["category_source"] == "ai":
            continue  # keep Claude's earlier answer if rules have nothing better
        if (category, source) != (r["category"], r["category_source"]):
            conn.execute("UPDATE transactions SET category = ?, category_source = ? WHERE id = ?", (category, source, r["id"]))
            changed += 1
    return changed


def set_category(conn: sqlite3.Connection, txn_id: int, category: str | None, apply_to_merchant: bool = True) -> int:
    """Manually set a category; by default remember it for the merchant and apply to its other transactions."""
    row = conn.execute("SELECT merchant FROM transactions WHERE id = ?", (txn_id,)).fetchone()
    if row is None:
        return 0
    conn.execute("UPDATE transactions SET category = ?, category_source = 'manual' WHERE id = ?", (category, txn_id))
    updated = 1
    if apply_to_merchant and category:
        conn.execute(
            "INSERT INTO merchant_categories(merchant, category, source) VALUES (?, ?, 'manual') "
            "ON CONFLICT(merchant) DO UPDATE SET category = excluded.category, source = 'manual'",
            (row["merchant"], category),
        )
        cur = conn.execute(
            "UPDATE transactions SET category = ?, category_source = 'learned' "
            "WHERE merchant = ? AND id != ? AND category_source != 'manual'",
            (category, row["merchant"], txn_id),
        )
        updated += cur.rowcount
    return updated

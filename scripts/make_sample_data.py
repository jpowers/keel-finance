"""Generate a year of realistic, fictional statements in sample_data/ for trying the app.

    uv run python scripts/make_sample_data.py

Produces files in the formats real institutions use:
  checking.csv        bank CSV, signed Amount column, a preamble line
  credit_card.csv     card CSV where purchases are POSITIVE (Amex/Discover style)
  rewards_card.qfx    OFX/QFX (SGML) credit card statement
  brokerage.csv       brokerage positions export
"""

from __future__ import annotations

import csv
import random
from datetime import date, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"
random.seed(7)
END = date(2026, 10, 31)
START = date(2025, 11, 1)


def days():
    d = START
    while d <= END:
        yield d
        d += timedelta(days=1)


def monthly(day: int):
    for d in days():
        if d.day == day:
            yield d


checking: list[tuple[date, str, float]] = []
card: list[tuple[date, str, float]] = []   # amounts as "money out = negative" internally
qfx: list[tuple[date, str, float]] = []

for d in days():
    if d.weekday() == 4 and ((d - START).days // 7) % 2 == 0:
        checking.append((d, "ACME CORP PAYROLL PPD ID: 1234567890", 3150.00))
for d in monthly(1):
    checking.append((d, "ONLINE PAYMENT RENT - OAKWOOD PROPERTY MGMT", -2100.00))
for d in monthly(5):
    checking.append((d, "EVERSOURCE ENERGY BILL PAY", -round(random.uniform(70, 190), 2)))
    checking.append((d + timedelta(days=2), "VERIZON WIRELESS PAYMENTS", -85.00 if d < date(2026, 6, 1) else -95.00))
for d in monthly(12):
    checking.append((d, "COMCAST XFINITY CABLE", -89.99))
    checking.append((d, "GEICO AUTO INSURANCE", -142.50))
for d in monthly(15):
    checking.append((d, "VANGUARD BUY INVESTMENT", -500.00))
    checking.append((d, "MONTHLY MAINTENANCE FEE", -12.00))
for d in monthly(20):
    checking.append((d, "PLANET FITNESS CLUB FEES", -24.99))
for d in monthly(25):
    checking.append((d, "CHASE CREDIT CRD AUTOPAY", 0.0))  # filled in below
for d in days():
    if random.random() < 0.03:
        checking.append((d, "ATM WITHDRAWAL 1234 MAIN ST", -float(random.choice([40, 60, 100]))))
    if random.random() < 0.02:
        checking.append((d, f"ZELLE TO {random.choice(['SAM', 'ALEX', 'JORDAN'])} REF #{random.randint(10000, 99999)}", -float(random.choice([20, 35, 50, 120]))))
checking.append((date(2026, 3, 3), "NSF OVERDRAFT FEE", -35.00))
checking.append((date(2026, 4, 14), "IRS USATAXPYMT", -1250.00))

# Card spending
subs = [("NETFLIX.COM 866-579-7172 CA", 15.49, 15.49, 3), ("SPOTIFY USA", 11.99, 11.99, 8), ("HULU 877-8244858 CA", 17.99, 17.99, 10),
        ("APPLE.COM/BILL 866-712-7753 CA", 2.99, 2.99, 14), ("DISNEY PLUS", 13.99, 15.99, 18), ("PEACOCK PREMIUM", 7.99, 7.99, 21),
        ("AUDIBLE*MEMBERSHIP", 14.95, 14.95, 27), ("NYTIMES DIGITAL", 25.00, 25.00, 9)]
for name, before, after, dom in subs:
    for d in monthly(dom):
        card.append((d, name, -(after if d >= date(2026, 5, 1) else before)))
for d in monthly(2):
    if d.month == 2:
        card.append((d, "AMAZON PRIME*ANNUAL", -139.00))

dining = ["DOORDASH*CHIPOTLE", "DOORDASH*SWEETGREEN", "UBER EATS PENDING", "TST* THE LOCAL TAVERN", "SQ *TACO SPOT", "PIZZERIA REGINA",
          "GRUBHUB*THAIEXPRESS"]
for d in days():
    r = random.random()
    if r < 0.30:
        card.append((d, random.choice(["STARBUCKS STORE 12345", "SQ *BLUE BOTTLE COFFEE", "DUNKIN #345678"]), -round(random.uniform(4.5, 8.5), 2)))
    if random.random() < 0.22:
        card.append((d, random.choice(dining), -round(random.uniform(18, 62), 2)))
    if d.weekday() in (5, 6) and random.random() < 0.7:
        card.append((d, random.choice(["WHOLEFDS MKT 10234", "TRADER JOE'S #512", "MARKET BASKET 44"]), -round(random.uniform(45, 160), 2)))
    if random.random() < 0.12:
        card.append((d, random.choice(["AMZN Mktp US*2K4LM1", "AMAZON.COM*RT5YH2", "TARGET 00012345", "HOME DEPOT #2611"]), -round(random.uniform(12, 140), 2)))
    if random.random() < 0.06:
        card.append((d, random.choice(["UBER *TRIP", "LYFT *RIDE SUN 8PM"]), -round(random.uniform(11, 38), 2)))
    if random.random() < 0.05:
        card.append((d, "SHELL OIL 57444", -round(random.uniform(35, 60), 2)))
    if random.random() < 0.015:
        card.append((d, random.choice(["CVS/PHARMACY #0123", "WALGREENS #4411"]), -round(random.uniform(8, 45), 2)))
card.append((date(2026, 7, 9), "DELTA AIR LINES", -486.20))
card.append((date(2026, 7, 9), "AIRBNB HMXYZ123", -912.44))
card.append((date(2026, 9, 3), "BLOOM HAIR STUDIO", -85.00))
card.append((date(2026, 8, 22), "TICKETMASTER", -164.00))
card.append((date(2026, 8, 22), "TICKETMASTER", -164.00))  # duplicate charge
card.append((date(2026, 6, 4), "TARGET 00012345", 42.18))  # refund
for d in monthly(28):
    if d >= date(2026, 1, 1) and d <= date(2026, 6, 30):
        card.append((d, "INTEREST CHARGE ON PURCHASES", -round(random.uniform(28, 61), 2)))

# Pay the card from checking each month with the prior month's spend (roughly)
for i, (d, desc, amt) in enumerate(checking):
    if desc.startswith("CHASE CREDIT CRD AUTOPAY"):
        prev = [a for (cd, ds, a) in card if ds != "PAYMENT THANK YOU" and (cd.year, cd.month) == ((d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12))]
        pay = round(-sum(prev), 2)
        checking[i] = (d, desc, -pay)
        card.append((d, "PAYMENT THANK YOU", pay))

# A second card in QFX format: travel & misc.
for d in days():
    if random.random() < 0.04:
        qfx.append((d, random.choice(["SEPHORA 0341", "ETSY.COM", "BEST BUY 00011", "CHEWY.COM", "PETCO 1234"]), -round(random.uniform(20, 120), 2)))
for d in monthly(16):
    qfx.append((d, "ADOBE *CREATIVE CLOUD", -59.99))
    qfx.append((d, "PRIME VIDEO CHANNELS", -8.99))
qfx.append((date(2026, 3, 28), "FOREIGN TRANSACTION FEE", -14.22))
qfx.append((date(2026, 3, 27), "HOTEL LISBOA CENTRO", -474.10))


def write_checking():
    rows = sorted(checking)
    bal = 8400.0
    with open(OUT / "checking.csv", "w", newline="") as f:
        f.write("Account: Everyday Checking ...4821\n")
        w = csv.writer(f)
        w.writerow(["Date", "Description", "Amount", "Running Bal."])
        for d, desc, amt in rows:
            bal += amt
            w.writerow([d.strftime("%m/%d/%Y"), desc, f"{amt:.2f}", f"{bal:.2f}"])


def write_card():
    with open(OUT / "credit_card.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Description", "Card Member", "Account #", "Amount"])
        for d, desc, amt in sorted(card):
            # Amex-style: charges positive, payments/credits negative
            w.writerow([d.strftime("%m/%d/%Y"), desc, "J DOE", "-71004", f"{-amt:.2f}"])


def write_qfx():
    lines = ["OFXHEADER:100", "DATA:OFXSGML", "VERSION:102", "SECURITY:NONE", "ENCODING:USASCII", "CHARSET:1252",
             "COMPRESSION:NONE", "OLDFILEUID:NONE", "NEWFILEUID:NONE", "",
             "<OFX><SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS><DTSERVER>20261101120000</SONRS></SIGNONMSGSRSV1>",
             "<CREDITCARDMSGSRSV1><CCSTMTTRNRS><TRNUID>1<CCSTMTRS><CURDEF>USD<CCACCTFROM><ACCTID>XXXXXXXXXXXX9012</CCACCTFROM>",
             f"<BANKTRANLIST><DTSTART>{START:%Y%m%d}<DTEND>{END:%Y%m%d}"]
    total = 0.0
    for i, (d, desc, amt) in enumerate(sorted(qfx)):
        total += amt
        lines.append(f"<STMTTRN><TRNTYPE>{'DEBIT' if amt < 0 else 'CREDIT'}<DTPOSTED>{d:%Y%m%d}120000.000<TRNAMT>{amt:.2f}"
                     f"<FITID>2026{i:06d}<NAME>{desc.replace('&', '&amp;')}</STMTTRN>")
    lines.append(f"</BANKTRANLIST><LEDGERBAL><BALAMT>{total:.2f}<DTASOF>{END:%Y%m%d}</LEDGERBAL></CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1></OFX>")
    (OUT / "rewards_card.qfx").write_text("\n".join(lines))


def write_brokerage():
    with open(OUT / "brokerage.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Account Number", "Account Name", "Symbol", "Description", "Quantity", "Last Price", "Current Value", "Cost Basis Total"])
        for sym, name, q, p, cb in [("VTI", "VANGUARD TOTAL STOCK MARKET ETF", 112.5, 298.40, 26100), ("VXUS", "VANGUARD TOTAL INTL STOCK ETF", 140, 66.12, 8600),
                                     ("BND", "VANGUARD TOTAL BOND MARKET ETF", 60, 73.05, 4500), ("SPAXX**", "FIDELITY GOVERNMENT MONEY MARKET", 3250, 1.0, 3250)]:
            w.writerow(["Z12345678", "Individual", sym, name, q, f"${p:,.2f}", f"${q * p:,.2f}", f"${cb:,.2f}"])
        w.writerow([])
        w.writerow(["Account Total", "", "", "", "", "", "", ""])


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    write_checking(); write_card(); write_qfx(); write_brokerage()
    print(f"Wrote sample statements to {OUT}")

from datetime import date

import pytest

from keel_finance.importers import ImportError_, parse_file
from keel_finance.importers.base import parse_amount, parse_date


@pytest.mark.parametrize("raw,expected", [
    ("$1,234.56", 1234.56), ("(12.00)", -12.0), ("-5", -5.0), ("12.00 CR", 12.0), ("12.00 DR", -12.0), ("", None), ("+3.10", 3.1),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


def test_parse_date_formats():
    assert parse_date("03/04/2026") == date(2026, 3, 4)
    assert parse_date("2026-03-04") == date(2026, 3, 4)
    assert parse_date("3/4/26") == date(2026, 3, 4)
    assert parse_date("2026-03-04T10:00:00") == date(2026, 3, 4)


def test_csv_signed_amount_with_preamble():
    data = b"Account: Checking ...1234\nDate,Description,Amount\n01/02/2026,COFFEE,-4.50\n01/03/2026,PAYROLL,2000.00\n"
    stmt = parse_file("x.csv", data, account_type="checking")
    assert [(t.description, t.amount) for t in stmt.transactions] == [("COFFEE", -4.5), ("PAYROLL", 2000.0)]


def test_csv_debit_credit_columns():
    data = b"Posting Date,Description,Debit,Credit\n2026-01-02,GROCER,54.10,\n2026-01-05,REFUND,,10.00\n"
    stmt = parse_file("x.csv", data, account_type="checking")
    assert [t.amount for t in stmt.transactions] == [-54.10, 10.0]


def test_csv_card_positive_purchases_auto_flipped():
    rows = "\n".join(f"01/{d:02d}/2026,STORE {d},{10 + d}.00" for d in range(1, 10))
    data = ("Date,Description,Amount\n" + rows + "\n01/20/2026,PAYMENT THANK YOU,-200.00\n").encode()
    stmt = parse_file("x.csv", data, account_type="credit_card")
    assert all(t.amount < 0 for t in stmt.transactions if t.description.startswith("STORE"))
    assert stmt.transactions[-1].amount == 200.0
    assert stmt.warnings


def test_csv_card_negative_purchases_untouched():
    data = b"Transaction Date,Post Date,Description,Category,Type,Amount\n01/02/2026,01/03/2026,CAFE,Food & Drink,Sale,-4.50\n01/04/2026,01/04/2026,Payment Thank You,,Payment,100.00\n"
    stmt = parse_file("x.csv", data, account_type="credit_card")
    assert [t.amount for t in stmt.transactions] == [-4.5, 100.0]
    assert stmt.transactions[0].date == date(2026, 1, 2)  # transaction date preferred over post date


def test_csv_type_column():
    data = b"Date,Description,Amount,Transaction Type\n01/02/2026,STORE,25.00,Debit\n01/03/2026,DEPOSIT,100.00,Credit\n"
    stmt = parse_file("x.csv", data, account_type="checking")
    assert [t.amount for t in stmt.transactions] == [-25.0, 100.0]


def test_holdings_csv():
    data = b"Symbol,Description,Quantity,Last Price,Current Value\nVTI,TOTAL MKT,10,$250.00,\"$2,500.00\"\nAccount Total,,,,\n"
    stmt = parse_file("positions.csv", data, account_type="investment")
    assert stmt.kind == "holdings_csv"
    assert [(h.symbol, h.value) for h in stmt.holdings] == [("VTI", 2500.0)]


SGML = b"""OFXHEADER:100
DATA:OFXSGML

<OFX><CREDITCARDMSGSRSV1><CCSTMTTRNRS><CCSTMTRS><BANKTRANLIST>
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260105120000.000<TRNAMT>-12.34<FITID>A1<NAME>NETFLIX.COM</STMTTRN>
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20260110<TRNAMT>50.00<FITID>A2<NAME>PAYMENT<MEMO>THANK YOU</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>-512.10<DTASOF>20260131</LEDGERBAL></CCSTMTRS></CCSTMTTRNRS></CREDITCARDMSGSRSV1></OFX>"""


def test_ofx_sgml_credit_card():
    stmt = parse_file("s.qfx", SGML, account_type="checking")
    assert stmt.account_type_hint == "credit_card"
    assert [(t.amount, t.external_id, t.description) for t in stmt.transactions] == [
        (-12.34, "A1", "NETFLIX.COM"), (50.0, "A2", "PAYMENT THANK YOU")]
    assert stmt.balance == -512.10 and stmt.balance_as_of == date(2026, 1, 31)


def test_pdf_gives_helpful_error():
    with pytest.raises(ImportError_, match="CSV or QFX"):
        parse_file("statement.pdf", b"%PDF-1.7", account_type="checking")


def test_garbage_csv_errors():
    with pytest.raises(ImportError_):
        parse_file("x.csv", b"foo,bar\n1,2\n", account_type="checking")

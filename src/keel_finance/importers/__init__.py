"""Pick the right parser for an uploaded file."""

from __future__ import annotations

from .base import ImportError_, ParsedStatement
from .csv_import import parse_csv
from .ofx_import import parse_ofx

SUPPORTED = ".csv, .tsv, .txt, .ofx, .qfx, .qbo"


def parse_file(filename: str, data: bytes, *, account_type: str, sign_mode: str = "auto") -> ParsedStatement:
    name = filename.lower()
    head = data[:2048].upper()
    if name.endswith((".ofx", ".qfx", ".qbo")) or b"OFXHEADER" in head or b"<OFX>" in head:
        return parse_ofx(data)
    if name.endswith(".pdf"):
        raise ImportError_("PDF statements aren't supported yet. Most banks offer a CSV or QFX download "
                           "next to the PDF (look for 'Download transactions' or 'Export').")
    if name.endswith((".csv", ".tsv", ".txt")) or b"," in head:
        return parse_csv(data, account_type=account_type, sign_mode=sign_mode)
    raise ImportError_(f"Unsupported file type. Supported: {SUPPORTED}")


__all__ = ["ImportError_", "ParsedStatement", "parse_file", "SUPPORTED"]

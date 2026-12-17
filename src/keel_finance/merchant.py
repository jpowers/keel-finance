"""Turn raw statement descriptions into stable merchant names.

"SQ *BLUE BOTTLE COFFEE 0423 SAN FRANCISCO CA" -> "Blue Bottle Coffee"
"""

from __future__ import annotations

import re

# Payment-processor / card-network prefixes that hide the real merchant.
_PREFIXES = [
    r"SQ \*", r"SQU\*", r"TST\* ?", r"PP\*", r"PAYPAL \*", r"SP \* ?", r"SP\+? ",
    r"POS (PURCHASE|DEBIT|WITHDRAWAL)? ?", r"DEBIT CARD PURCHASE ?", r"CARD PURCHASE ?",
    r"PURCHASE AUTHORIZED ON \d\d/\d\d ?", r"RECURRING PAYMENT ?", r"CHECKCARD \d{4} ?",
    r"DBT CRD \d+ ?", r"ACH (DEBIT|CREDIT) ?", r"ONLINE PAYMENT ?", r"PREAUTHORIZED DEBIT ?",
    r"VISA DDA PUR ?", r"WWW\.", r"DD \*", r"IC\* ?", r"BT\* ?", r"GOOGLE \*", r"APPLE\.COM/BILL",
]
_PREFIX_RE = re.compile(r"^(?:" + "|".join(_PREFIXES) + r")", re.I)

_US_STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()

_NOISE_RES = [
    re.compile(r"\b\d{2}/\d{2}(/\d{2,4})?\b"),            # dates
    re.compile(r"#\s?\d+"),                                 # store numbers "#1234"
    re.compile(r"\b(x+|\*+)\d{3,}\b", re.I),                # masked card numbers
    re.compile(r"\b\d{3,}[-\s]?\d{3,}[-\s]?\d{2,}\b"),     # phone numbers / long refs
    re.compile(r"\b(?=[A-Z]*\d)(?=\d*[A-Z])[A-Z0-9]{6,}\b"),  # reference codes mixing letters+digits
    re.compile(r"\b(REF|PPD|WEB|CCD|ID:|CONF|TRACE|ARC)\b.*$"), # ACH/Zelle trailing reference data
    re.compile(r"\b\d+\b"),                                 # bare numbers
    re.compile(r"\s+(" + "|".join(_US_STATES) + r")$"),     # trailing state code
]
# "BLUE BOTTLE COFFEE 0423 SAN FRANCISCO CA": everything after the store number is location.
_STORE_THEN_CITY_RE = re.compile(r"^(.+?[A-Z].*?)\s+#?\d{3,}\b.*\s(?:" + "|".join(_US_STATES) + r")$")
_DOMAIN_RE = re.compile(r"\.(COM|NET|ORG|CO|IO)\b", re.I)

# Names that should keep a canonical spelling after title-casing.
_CANONICAL = {
    "AMZN": "Amazon", "AMZN MKTP": "Amazon", "AMAZON MKTPL": "Amazon", "AMAZON.COM": "Amazon",
    "AMAZON MARKETPLACE": "Amazon", "PRIME VIDEO": "Amazon Prime Video", "UBER EATS": "Uber Eats",
    "APPLE.COM/BILL": "Apple", "APPLE.COM": "Apple", "GOOGLE *YOUTUBE": "YouTube", "UBER": "Uber", "LYFT": "Lyft", "NETFLIX": "Netflix", "SPOTIFY": "Spotify", "HULU": "Hulu",
    "DOORDASH": "DoorDash", "GRUBHUB": "Grubhub", "STARBUCKS": "Starbucks", "TARGET": "Target",
    "WALMART": "Walmart", "WAL-MART": "Walmart", "COSTCO": "Costco", "WHOLEFDS": "Whole Foods",
    "WHOLE FOODS": "Whole Foods", "TRADER JOE": "Trader Joe's", "CHEWY": "Chewy", "7-ELEVEN": "7-Eleven", "7 ELEVEN": "7-Eleven",
}


def normalize(description: str) -> str:
    text = " ".join(description.upper().split())
    for key, name in _CANONICAL.items():
        if text.startswith(key):
            return name
    # Strip a couple of layers of prefixes ("POS PURCHASE SQ *FOO").
    for _ in range(3):
        new = _PREFIX_RE.sub("", text).strip()
        if new == text:
            break
        text = new

    for key, name in _CANONICAL.items():
        if text.startswith(key):
            return name

    if m := _STORE_THEN_CITY_RE.match(text):
        text = m.group(1)
    text = _DOMAIN_RE.sub("", text)
    for rx in _NOISE_RES:
        text = rx.sub(" ", text)
    text = re.sub(r"[*_]+", " ", text)
    text = " ".join(text.split()).strip(" -.,")

    # Statement descriptors often append a city: keep at most the first 4 words.
    words = text.split()
    if len(words) > 4:
        words = words[:4]
    text = " ".join(words)
    if not text:
        return description.strip()[:40] or "Unknown"
    return _titlecase(text)


_ACRONYMS = {"ATM", "IRS", "NSF", "CVS", "USA", "HBO", "BP", "TJ", "AT&T", "PG&E", "UPS", "USPS", "DMV", "HOA",
             "LLC", "INC", "NYC", "BBQ", "KFC", "IHOP", "AMC", "HSA", "FSA", "ACH", "LA", "NY", "SF", "TV", "AI", "TD", "BJ'S", "H&M"}


def _titlecase(text: str) -> str:
    out = []
    for w in text.split():
        if w in _ACRONYMS or (len(w) <= 4 and w.isalpha() and not any(v in w for v in "AEIOUY")):
            out.append(w)  # "CVS", "NSF", "TJX" stay upper
        else:
            # Capitalize each alphabetic run: "CVS/PHARMACY" -> "CVS/Pharmacy", "TRADER JOE'S" -> "Joe's"
            out.append(re.sub(r"[A-Z][A-Z']*", lambda m: m.group(0) if m.group(0) in _ACRONYMS else m.group(0).capitalize(), w))
    small = {"To", "Of", "And", "The", "On", "For", "At", "In"}
    return " ".join(x.lower() if i and x in small else x for i, x in enumerate(out))

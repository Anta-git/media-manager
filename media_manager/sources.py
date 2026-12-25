"""Work out where a file came from, and when, from its filename alone.

Many sites strip metadata, but their filenames often encode a timestamp:
 - Twitter image names are base64url whose first 8 bytes are a "snowflake" ID.
 - Tweet IDs (used by many downloaders) are the same kind of ID in decimal.
 - Some sites use the Unix time in milliseconds (13 digits) or microseconds (16).
"""
import base64, re, time
from datetime import datetime

# Every source the app can assign. Files with any other are identified again at startup.
NAMES = ("Twitter", "Timestamped", "Pixiv", "Screenshot", "Camera", "Unknown")
TWITTER_EPOCH_MS = 1288834974657
_DUP = re.compile(r"(\s*\(\d+\)|\s*-\s*copy)+$", re.I)          # "name (1)", "name - Copy"
_SIZE = re.compile(r"([_\-:](orig|large|medium|small|\d{3,4}x\d{3,4}))$", re.I)


def _date(ms, earliest_year):
    if not 0 < ms < (time.time() + 86400) * 1000:
        return None
    d = datetime.fromtimestamp(ms / 1000)
    return d if d.year >= earliest_year else None


def _snowflake(n):
    return _date((n >> 22) + TWITTER_EPOCH_MS, 2010) if n >> 22 else None


def identify(name):
    """Return (source or None, datetime or None) for a filename."""
    stem = name.rsplit(".", 1)[0]
    stem = _SIZE.sub("", _DUP.sub("", stem)).strip()

    m = re.fullmatch(r"(\d{13}|\d{16})s?", stem)
    if m:
        digits = m[1]
        d = _date(int(digits) / (1 if len(digits) == 13 else 1000), 2003)
        if d:
            return "Timestamped", d

    # Media keys: low sequence bits are almost always near zero, which rules
    # out ordinary 15-letter words that happen to be valid base64.
    if re.fullmatch(r"[A-Za-z0-9_-]{15}", stem):
        n = int.from_bytes(base64.urlsafe_b64decode(stem + "=")[:8], "big")
        d = _snowflake(n)
        if d and (n & 0xFFF) < 256:
            return "Twitter", d

    m = re.search(r"(?<!\d)(\d{18,19})(?!\d)", stem)
    if m:
        d = _snowflake(int(m[1]))
        if d and d.year >= 2014:
            return "Twitter", d

    if re.fullmatch(r"\d{5,9}_p\d+", stem):
        return "Pixiv", None

    m = re.search(r"(?<!\d)(20\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)", stem)
    if m:
        try:
            d = datetime(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            d = None
        if d and d.timestamp() <= time.time() + 86400:
            return ("Screenshot" if re.search("screen", stem, re.I) else None), d
    return ("Screenshot" if re.search(r"screen\s?-?shot", stem, re.I) else None), None

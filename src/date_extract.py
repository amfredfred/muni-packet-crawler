"""
Best-effort meeting-date extraction for a matched packet link.

Meeting listing pages vary wildly across the ~1,700 different municipal
sites/platforms this crawls: some (Municode/Legistar-style tables) expose a
machine-readable ISO datetime right next to the link; others only have the
date embedded in the link's own text or URL slug (e.g.
".../1-12-23-Planning-Commission-Minutes.pdf"); others need a nearby
row/list-item container. This is NOT a universal solution — it materially
improves coverage for common cases and returns None rather than guessing
wrong when it can't confidently parse a date. Other locales beyond English
and Spanish remain a known gap.

Extraction order matters and is deliberately narrow-to-wide:
  1. The anchor's own text, then its href/URL — these are almost always
     about the one specific document, so a date found here is trustworthy.
  2. A nearby structural row (<tr>/<li>/<article>) if one exists close by.
  3. Nothing wider than that. A flat WordPress-style block where dozens of
     unrelated links share one big container (no per-item wrapper at all)
     is common, and searching that whole container for "a date" previously
     picked up an unrelated date (e.g. a "last updated" stamp) and wrongly
     attached it to every link in the block — see the Fruitport, MI
     regression this was built to fix. Returning None is strictly better
     than a wrong shared date once the search has to go that wide.
"""

import re
from datetime import date, datetime, timedelta
from urllib.parse import unquote

from bs4.element import Tag

ISO_ATTR_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
ENGLISH_MONTHS = (
    r"(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
)
TEXT_DATE_RE = re.compile(
    rf"\b{ENGLISH_MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b", re.I
)
ORDINAL_SUFFIX_RE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)\b", re.I)
# Matches slash-, dash-, or dot-separated numeric dates, 2- or 4-digit year:
# "07/20/2026", "8-8-23", "1-12-23", "1.14.2019" (dot form found live in
# Mesilla, NM's minutes — was silently failing to parse, which meant old
# 2018-era records defaulted to "unknown date" and survived the
# past-meeting filter instead of being correctly excluded). Assumes US
# month-day-year order. The separator is captured and back-referenced
# (\2 twice) so it must be the SAME character both times — without that,
# a WordPress upload path like ".../2026/03/12.29.25-Packet.pdf" matched
# "03/12.29" by splicing the URL's own year/month folder together with
# part of the filename's date, producing a nonsense result (parsed as
# 2029-03-12 instead of the real 2025-12-29 sitting right there). Confirmed
# live on Stockbridge, MI packets before this fix.
NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})([-/.])(\d{1,2})\2(\d{2}|\d{4})\b")

# Date shapes that only turn up in URLs and filenames: no separators at all,
# as in CivicPlus AgendaCenter's ".../ViewFile/Agenda/_11102026-123" (MMDDYYYY)
# and names like "20261116-Warrant.pdf" (YYYYMMDD), or year-first with dashes.
# The digit lookarounds stop these firing inside longer numbers such as
# upload timestamps; "/" is left out of ISO_URL_RE so that a WordPress
# ".../2026/03/" upload folder is never read as a date.
COMPACT_MDY_RE = re.compile(r"(?<!\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(20\d{2})(?!\d)")
COMPACT_YMD_RE = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
ISO_URL_RE = re.compile(r"(?<!\d)(20\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)")

SPANISH_MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}
SPANISH_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+de\s+("
    + "|".join(SPANISH_MONTHS)
    + r")\s+de\s+(\d{4})\b",
    re.I,
)

TEXT_DATE_FORMATS = ["%B %d %Y", "%b %d %Y"]
ROW_TAGS = {"tr", "li", "article"}
MAX_ANCESTOR_HOPS = 4

# Defense-in-depth against any remaining false-positive match (regex bugs,
# or a genuine typo on the source site — Goodrich, MI's own page literally
# says "November 27, 3023"): a meeting dated before this project existed,
# or further ahead than any town posts an agenda, is far more likely a bad
# parse or a typo than a real fact. Treated as unparseable (None) rather
# than kept, so the next date source gets a chance. Agendas and hearing
# notices go up days or weeks ahead; what turned up further out was all
# wrong — minutes "dated" 2027 (West Branch, IA: P&Zmin_12_11_27.pdf), a
# "September 28, 2028" link whose own URL says 2026 (Gering, NE).
MIN_PLAUSIBLE_YEAR = 2015
MAX_DAYS_AHEAD = 90


def _plausible(d: date | None) -> date | None:
    if d is None:
        return None
    if d.year >= MIN_PLAUSIBLE_YEAR and d <= date.today() + timedelta(days=MAX_DAYS_AHEAD):
        return d
    return None


# A WordPress ".../uploads/2022/09/..." or Drupal ".../files/2026-11/..."
# folder says when the file was uploaded. A meeting months away from that is
# a date picked up from the wrong place: Underwood, IA's 2021 and 2022
# agendas were all "dated" Dec 8, 2026 from a line of text beside them.
UPLOAD_FOLDER_RE = re.compile(r"/(20\d{2})[/-](0[1-9]|1[0-2])/")
UPLOAD_DAYS_BEFORE = 62  # a file uploaded up to ~2 months after its meeting
UPLOAD_DAYS_AFTER = 150  # or posted up to ~5 months ahead of it


def _matches_upload_folder(d: date, href: str) -> bool:
    m = UPLOAD_FOLDER_RE.search(href)
    if not m:
        return True
    uploaded = date(int(m.group(1)), int(m.group(2)), 1)
    return uploaded - timedelta(days=UPLOAD_DAYS_BEFORE) <= d <= uploaded + timedelta(days=UPLOAD_DAYS_AFTER)


def _try_parse_iso(text: str) -> date | None:
    m = ISO_ATTR_RE.search(text)
    if not m:
        return None
    try:
        return _plausible(datetime.fromisoformat(m.group(0)).date())
    except ValueError:
        return None


def _try_parse_numeric(text: str) -> date | None:
    m = NUMERIC_DATE_RE.search(text)
    if not m:
        return None
    month, _sep, day, year = m.groups()
    year_num = int(year)
    if year_num < 100:
        year_num += 2000
    try:
        return _plausible(date(year_num, int(month), int(day)))
    except ValueError:
        return None


def _try_parse_url_date(href: str) -> date | None:
    for pattern, month_first in ((COMPACT_MDY_RE, True), (COMPACT_YMD_RE, False), (ISO_URL_RE, False)):
        m = pattern.search(href)
        if not m:
            continue
        a, b, c = (int(g) for g in m.groups())
        year, month, day = (c, a, b) if month_first else (a, b, c)
        try:
            parsed = _plausible(date(year, month, day))
        except ValueError:
            continue
        if parsed:
            return parsed
    return None


def _try_parse_spanish(text: str) -> date | None:
    m = SPANISH_DATE_RE.search(text)
    if not m:
        return None
    day, month_name, year = m.groups()
    try:
        return _plausible(date(int(year), SPANISH_MONTHS[month_name.lower()], int(day)))
    except ValueError:
        return None


def _try_parse_any(text: str) -> date | None:
    m = TEXT_DATE_RE.search(text)
    if m:
        cleaned = ORDINAL_SUFFIX_RE.sub(r"\1", m.group(0)).replace(",", "")
        # "Sept" is a common informal abbreviation strptime's %b doesn't
        # recognize (it expects the 3-letter "Sep"); trailing periods after
        # any abbreviated month ("Sept.", "Jan.") also aren't accepted.
        cleaned = re.sub(r"\bSept\b", "Sep", cleaned, flags=re.I)
        cleaned = re.sub(rf"\b({ENGLISH_MONTHS})\.", r"\1", cleaned, flags=re.I)
        for fmt in TEXT_DATE_FORMATS:
            try:
                parsed = _plausible(datetime.strptime(cleaned, fmt).date())
                if parsed:
                    return parsed
            except ValueError:
                continue
    return _try_parse_numeric(text) or _try_parse_spanish(text)


def find_nearby_row(anchor: Tag) -> Tag | None:
    """Nearest structural row ancestor, only within MAX_ANCESTOR_HOPS —
    returns None (rather than an arbitrary distant ancestor) if none is
    found that close, since a container that wide is usually shared by
    many unrelated links."""
    node = anchor
    for _ in range(MAX_ANCESTOR_HOPS):
        parent = node.find_parent()
        if parent is None:
            return None
        if parent.name in ROW_TAGS:
            return parent
        node = parent
    return None


def extract_meeting_date(anchor: Tag) -> date | None:
    parsed = _extract_meeting_date(anchor)
    if parsed and not _matches_upload_folder(parsed, unquote(anchor.get("href", ""))):
        return None
    return parsed


def _extract_meeting_date(anchor: Tag) -> date | None:
    own_text = anchor.get_text(" ", strip=True)
    parsed = _try_parse_any(own_text)
    if parsed:
        return parsed

    href = unquote(anchor.get("href", ""))
    parsed = _try_parse_any(href.replace("-", " ").replace("_", " ").replace("/", " "))
    if parsed:
        return parsed
    # Re-check href with separators intact too — numeric regex needs them.
    parsed = _try_parse_numeric(href.replace("_", "-")) or _try_parse_url_date(href)
    if parsed:
        return parsed

    row = find_nearby_row(anchor)
    if row is None:
        return None

    for tag in row.find_all(True):
        for attr in ("content", "datetime"):
            value = tag.get(attr)
            if value:
                parsed = _try_parse_iso(value)
                if parsed:
                    return parsed

    return _try_parse_any(row.get_text(" ", strip=True))


def is_upcoming(meeting_date: date | None, today: date | None = None) -> int | None:
    """1 = upcoming/today, 0 = past, None = date unknown (not discarded)."""
    if meeting_date is None:
        return None
    ref = today or date.today()
    return 1 if meeting_date >= ref else 0

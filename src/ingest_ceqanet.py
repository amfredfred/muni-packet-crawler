"""
CEQAnet ingester: California's environmental review register as a source
of planning leads, alongside crawling each town's own site.

Every California public agency files its CEQA documents with CEQAnet
(ceqanet.lci.ca.gov): initial studies and negative declarations before a
project's hearing, EIRs, and notices of exemption or determination after
a decision. A city or county filing one for a rezone, use permit,
subdivision or variance is a planning commission or zoning board item,
usually with a named applicant and the documents attached.

  1. One CSV request per month of the date range gives every filing:
     lead agency, document type, title, description, local actions,
     cities, counties, parcels and review period.
  2. Each is classified from the CSV alone: actions tags the land-use
     actions it involves, and keywords the project keywords they fall
     under (Planning Commission, Zoning Board, Board of Adjustment,
     Liquor License, License). A lead is an upcoming item: a city's or
     county's filing with a keyword, whoever is behind it, whose decision
     is still ahead. Notices of exemption and determination come after
     the decision, so they aren't leads, and they close any earlier filing
     of the same project. Road work, utilities, state agencies' filings
     and the rest are kept, never read further, with lead_reason saying
     why.
  3. Each lead's page is read once, for the project applicant (only named
     there) and the attachments. The best attachment becomes primary_pdf:
     the environmental document itself, else a notice, else an appendix,
     never a transmittal or summary form, and it's confirmed to be a PDF.
  4. The hearing date, which CEQAnet has no field for, is looked for in
     the description, then in the notice attachments (a notice of intent
     usually names the hearing), then in a small primary document. A lead
     whose hearing has passed, or whose comment period ended long ago with
     no hearing named, is closed.
  5. When the search in step 1 can't be read (since December 2026 it sits
     behind a bot check; the document and project pages don't), the saved
     leads are still kept current: closed when their hearing has passed or
     their project page lists a later exemption or determination, and
     their pages read if they weren't yet (see update_saved_leads). No new
     leads come in until the search works again.

Requests go out one a second, identified as this crawler.

    python src/ingest_ceqanet.py                  # since the last run (30 days the first time)
    python src/ingest_ceqanet.py --days 60
    python src/ingest_ceqanet.py --since 2026-10-01 --until 2026-10-31
    python src/ingest_ceqanet.py --report         # leads and their PDFs; no network
"""

import argparse
import csv
import io
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import redirect_console_if_headless
redirect_console_if_headless("ceqa_engine.log")

import requests
import urllib3
from bs4 import BeautifulSoup

from db import get_connection
from pdf_review import document_text

BASE_URL = "https://ceqanet.lci.ca.gov"
HEADERS = {"User-Agent": "muni-packet-crawler/0.1 (public meeting agenda indexer)", "Accept": "text/html,text/csv,*/*;q=0.8"}
SECONDS_BETWEEN_REQUESTS = 1.0
CSV_TIMEOUT = 300
PAGE_TIMEOUT = 30
FIRST_RUN_DAYS = 30
OVERLAP_DAYS = 3  # a filing can be posted a day or two after it's received
CHUNK_DAYS = 31

_last_request = 0.0


def get(url: str, **kwargs) -> requests.Response:
    global _last_request
    wait = _last_request + SECONDS_BETWEEN_REQUESTS - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    try:
        return requests.get(url, headers=HEADERS, **kwargs)
    finally:
        _last_request = time.monotonic()


# --- classification ---------------------------------------------------------

# "Los Angeles, City of", "Truckee, Town of", "San Francisco, City and
# County of", "Kern County" — but not "Orange County Transportation
# Authority" or "Long Beach, Port of".
LOCAL_AGENCY_RE = re.compile(r",\s*(?:City|Town)(?:\s+and\s+County)?\s+of\s*$|^[A-Z][\w .'-]*\sCounty\s*$")
CITY_AGENCY_RE = re.compile(r"^(?P<name>.+?),\s*(?:City|Town)(?:\s+and\s+County)?\s+of\s*$")

# The NOC "Local Action" field, filled in for initial studies, negative
# declarations, NOPs and EIRs. Notices of exemption and determination
# don't have it, so their title and description are read instead.
NOC_ACTIONS = {
    "rezone": "rezone", "prezone": "rezone", "general plan amendment": "general plan",
    "general plan update": "general plan", "general plan element": "general plan", "community plan": "general plan",
    "specific plan": "specific plan", "master plan": "specific plan", "planned unit development": "site plan",
    "site plan": "site plan", "use permit": "use permit", "land division (subdivision, etc.)": "subdivision",
    "coastal permit": "coastal permit", "annexation": "annexation", "variance": "variance",
}
# Words match in any case, short forms (CUP, GPA) only in capitals.
TEXT_ACTIONS = [
    ("use permit", re.compile(r"(?i:\buse\s+permits?\b)|\bCUPs?\b")),
    ("variance", re.compile(r"\bvariances?\b", re.I)),
    ("rezone", re.compile(r"\b(?:pre)?rezon\w*|\bzone\s+(?:change|reclassification)|\bzoning\s+(?:map\s+|text\s+|ordinance\s+)?amendment|\bzone\s+text\s+amendment", re.I)),
    ("general plan", re.compile(r"(?i:\bgeneral\s+plan\s+(?:amendment|update|land\s+use\s+(?:map\s+)?(?:change|designation)))|\bGPAs?\b")),
    ("subdivision", re.compile(r"\btentative\s+(?:parcel|tract|subdivision)\s+map|\bsubdivi\w+|\bparcel\s+map|\blot\s+(?:line\s+adjustment|split)|\bvesting\s+(?:tentative\s+)?map", re.I)),
    # Not a bare "site plan": Kern County's oil-well exemptions all say
    # "equipment is detailed on page two of the Site Plan".
    ("site plan", re.compile(r"\bsite\s+(?:plan|development)\s+(?:review|permit|approval)|\bdesign\s+review|\b(?:precise\s+)?development\s+(?:plan|permit)\b|\bplanned\s+(?:unit\s+)?development|\bplot\s+plan\b", re.I)),
    ("specific plan", re.compile(r"\bspecific\s+plan", re.I)),
    ("coastal permit", re.compile(r"\bcoastal\s+(?:development\s+)?permit", re.I)),
    ("liquor", re.compile(r"(?i:\balcohol\w*|\bliquor|\btype[-\s]?(?:20|21|41|47|48)\s+(?:ABC\s+)?(?:license|alcohol|on-sale|off-sale))|\bABC\s+(?:license|type)", )),
    # A license a licensing board hears, not a property "License Agreement"
    # or "Real Estate License" between agencies, or a "licensed contractor".
    ("license", re.compile(
        r"\b(?:business|cannabis|dispensary|entertainment|amusement|massage|tobacco|dance\s*hall|bingo|card\s*room"
        r"|taxi|peddler|vendor|second-?hand|pawn|firearms?|kennel|special\s+event)\s+licens(?:e|es|ing)\b"
        r"|\blicens(?:e|ing)\s+(?:application|board|commission|hearing)s?\b",
        re.I,
    )),
]


def parse_date(value: str) -> str | None:
    value = (value or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    return None


# The project's keyword list (crawl_sites.BOARD_KEYWORDS), as each action
# reaches it in California: rezones, plans, maps, design review and use
# permits go to the planning commission, variances to the zoning board
# (a zoning administrator or board of zoning adjustment).
ACTION_KEYWORDS = {
    "rezone": "Planning Commission", "general plan": "Planning Commission", "specific plan": "Planning Commission",
    "subdivision": "Planning Commission", "site plan": "Planning Commission", "coastal permit": "Planning Commission",
    "annexation": "Planning Commission", "use permit": "Planning Commission", "variance": "Zoning Board",
    "liquor": "Liquor License", "license": "License",
}
# A board the filing names itself overrides that guess.
NAMED_BOARDS = [
    ("Board of Adjustment", re.compile(r"\bboard\s+of\s+(?:zoning\s+)?adjustments?\b", re.I)),
    ("Zoning Board", re.compile(r"\bzoning\s+(?:board|administrator|hearing\s+officer|adjustment)", re.I)),
    ("Planning Board", re.compile(r"\bplanning\s+board\b", re.I)),
    ("Planning Commission", re.compile(r"\bplanning\s+(?:and\s+zoning\s+)?commission\b", re.I)),
]


# Filed after the agency has decided: an exemption (filed once the project
# is approved) or a determination (the approval itself).
DECIDED_TYPES = {"NOE": "decided: notice of exemption", "NOD": "decided: notice of determination"}


def classify(row: dict) -> tuple[list[str], list[str], bool, str]:
    """(the land-use actions the filing involves, the keywords they fall
    under, whether it's a lead, why). A city's or county's filing that
    falls under a keyword and isn't decided yet is a lead, whoever is
    behind it: a city's own wastewater plant or general plan update goes
    before its planning commission like anyone else's project."""
    actions: list[str] = []
    for part in re.split(r",\s*(?![^()]*\))", row.get("NOC Local Action") or ""):
        tag = NOC_ACTIONS.get(part.strip().lower())
        if tag and tag not in actions:
            actions.append(tag)
    text = " ".join([row.get("Document Title") or "", row.get("Project Title") or "", row.get("Document Description") or ""])
    for tag, pattern in TEXT_ACTIONS:
        if tag not in actions and pattern.search(text):
            actions.append(tag)
    keywords: list[str] = []
    for keyword, pattern in NAMED_BOARDS:
        if pattern.search(text) and keyword not in keywords:
            keywords.append(keyword)
    for tag in actions:
        keyword = ACTION_KEYWORDS.get(tag)
        if keyword and keyword not in keywords:
            keywords.append(keyword)
    if not LOCAL_AGENCY_RE.search((row.get("Lead Agency Name") or "").strip()):
        return actions, keywords, False, "not a city or county"
    if not keywords:
        return actions, keywords, False, "no keyword match"
    decided = DECIDED_TYPES.get((row.get("Document Type") or "").strip())
    if decided:
        return actions, keywords, False, decided
    return actions, keywords, True, "lead"


# --- hearing dates ----------------------------------------------------------

_MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.?"
DATE_IN_TEXT_RE = re.compile(rf"\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+20\d\d\b|\b\d{{1,2}}/\d{{1,2}}/20\d\d\b", re.I)
# A date is a hearing date when the text just before it says so ...
HEARING_BEFORE_RE = re.compile(
    r"\b(?:public\s+hearing|hearing|planning\s+commission|zoning\s+administrator|board\s+of\s+(?:supervisors|zoning\s+"
    r"adjustments?|adjustment)|city\s+council|town\s+council|design\s+review\s+board|scheduled|will\s+(?:consider|be\s+"
    r"considered|hold|meet)|meeting\s+(?:on|of)|(?:adjourned|continued|rescheduled|postponed)\s+to)\b",
    re.I,
)
# ... or the text right after it does: "ADJOURNED TO THE DECEMBER 17, 2026
# PLANNING COMMISSION MEETING" (Patterson, CA).
HEARING_AFTER_RE = re.compile(
    r"^\W*(?:at\s+[\d:]+\s*[ap]\.?m\.?\W*)?(?:regular\s+|special\s+|public\s+)?(?:planning\s+commission|zoning\s+"
    r"administrator|board\s+of\s+(?:supervisors|zoning\s+adjustments?|adjustment)|city\s+council|town\s+council)\s+"
    r"(?:regular\s+|special\s+)?(?:meeting|hearing)",
    re.I,
)
# ... and the words right before it aren't about some other date: "Please
# publish ... one time on, December 10, 2026", "comment period ends ...".
OTHER_DATE_BEFORE_RE = re.compile(
    r"\b(?:publish\w*|posted|dated|review\s+period|comment\s+period|begin\w*|ends?|ending|through|until|deadline"
    r"|received|submitted|prepared|issued|adopted|approved|certified|no\s+later\s+than)\b",
    re.I,
)
HEARING_LOOKBACK = 160
OTHER_DATE_LOOKBACK = 45
MAX_NOTICE_KB = 8000      # notices of intent are a page or two
MAX_PRIMARY_KB = 3000     # a short NOP is worth reading; a 6 MB initial study isn't


def _parse_text_date(text: str) -> date | None:
    cleaned = re.sub(r"(\d)(?:st|nd|rd|th)", r"\1", text).replace(",", " ").replace(".", " ")
    cleaned = re.sub(r"\bSept\b", "Sep", " ".join(cleaned.split()), flags=re.I)
    for fmt in ("%B %d %Y", "%b %d %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def find_hearing_date(text: str, today: date | None = None) -> date | None:
    """The first date in text, today or later and within a year, that the
    text just before it calls a hearing or commission meeting."""
    today = today or date.today()
    for m in DATE_IN_TEXT_RE.finditer(text):
        found = _parse_text_date(m.group(0))
        if found is None or found < today or found > today + timedelta(days=365):
            continue
        before = text[max(0, m.start() - HEARING_LOOKBACK): m.start()]
        if OTHER_DATE_BEFORE_RE.search(before[-OTHER_DATE_LOOKBACK:]):
            continue
        if HEARING_BEFORE_RE.search(before) or HEARING_AFTER_RE.search(text[m.end(): m.end() + 80]):
            return found
    return None


def download_text(url: str, max_kb: int) -> str:
    """The text of an attachment, skipped when it's bigger than max_kb."""
    try:
        with get(url, timeout=PAGE_TIMEOUT, stream=True) as resp:
            if resp.status_code != 200:
                return ""
            content = resp.raw.read(max_kb * 1024 + 1, decode_content=True)
    except (requests.RequestException, urllib3.exceptions.HTTPError):
        return ""
    if len(content) > max_kb * 1024:
        return ""
    return " ".join(document_text(content).split())


def hearing_from(description: str, attachments: list[dict], primary: dict | None) -> tuple[date | None, str | None]:
    """(hearing date, where it was found). The description costs nothing;
    each attachment read costs a download, so notices go first and only
    a small primary document is read after them."""
    found = find_hearing_date(description or "")
    if found:
        return found, "description"
    candidates = [a for a in attachments if a["kind"] == "notice" and (a["size_kb"] or 0) <= MAX_NOTICE_KB]
    if primary and primary not in candidates and (primary["size_kb"] or 0) <= MAX_PRIMARY_KB:
        candidates.append(primary)
    for att in candidates:
        found = find_hearing_date(download_text(att["url"], MAX_NOTICE_KB))
        if found:
            return found, att["title"]
    return None, None


# An applicant that is itself a public body: the city filing for its own
# project ("City of Beaumont"), a district, a state department. Recorded
# as has_private_applicant for reading the leads; it doesn't decide one.
AGENCY_APPLICANT_RE = re.compile(
    r"\b(?:city|town|county|state)\s+of\b|\bcounty\s*$|\bdepartment\b|\bcaltrans\b"
    r"|\b(?:water|sanitation|irrigation|fire|park|parks|recreation|school|community\s+services|utility|transit|hospital"
    r"|unified|flood\s+control|resource\s+conservation)\s+district\b|\b(?:housing|transportation|transit|joint\s+powers)\s+authority\b"
    r"|\buniversity\s+of\s+california\b|\bcalifornia\s+state\s+university\b|\bport\s+of\b|\bsuccessor\s+agency\b"
    r"|\bpublic\s+works\b|\bredevelopment\s+agency\b",
    re.I,
)


def private_applicant(applicant: dict | None) -> bool:
    if not applicant:
        return False
    who = (applicant.get("org") or "").strip() or (applicant.get("name") or "").strip()
    return bool(who) and not AGENCY_APPLICANT_RE.search(who)


# --- the filing page --------------------------------------------------------

# Attachment ranking: the environmental document itself, then notices
# (which carry the hearing date), then appendices; forms are never primary.
# Words match in any case, short forms (NOC, MND, NOI) only in capitals.
# Not "OCR": it only says the file was scanned to text ("Flattened OCR Santa
# Rosa Notice of Preparation" is the NOP itself); "NOC-OCR" is caught by NOC.
# A title that's only "Summary" ("Summary ocr") is the state's summary form.
FORM_RE = re.compile(
    r"(?i:\b(?:summary\s+form|transmittal|checklist|cover\s+(?:sheet|letter)|distribution\s+list|receipt|filing\s+fee"
    r"|apn\s+list)\b|^\W*summary(?:\s+(?:ocr|scan(?:ned)?|signed|final|v\d+))*\W*$)"
    r"|\bNOC\b"
)
DOCUMENT_RE = re.compile(
    r"(?i:\b(?:initial\s+study|mitigated\s+negative|negative\s+declaration|environmental\s+impact\s+report|addendum"
    r"|notice\s+of\s+exemption|notice\s+of\s+determination|notice\s+of\s+preparation|environmental\s+document"
    r"|final\s+document|draft\s+document))\b"
    r"|\b(?:IS[/\- ]?MND|MND|ND|EIR|DEIR|FEIR|SEIR|NOE|NOD|NOP)\b"
)
NOTICE_RE = re.compile(
    r"(?i:\b(?:notice\s+of\s+(?:intent|availability|(?:public\s+)?hearing)|public\s+(?:notice|hearing)|hearing\s+notice))\b"
    r"|\b(?:NOI|NOA|NOIA|NOH|NOPH)\b"
)
APPENDIX_RE = re.compile(r"\b(?:appendi\w*|appx|attachment|exhibit|technical|study|report|analysis|assessment|survey|memo)\b", re.I)
KIND_RANK = {"document": 3, "notice": 2, "appendix": 1, "form": 0}


def attachment_kind(title: str, group: str) -> tuple[str, bool]:
    """(kind, whether the title itself said so). By the attachment's own
    title first: the group label lists every kind in it ("Draft
    Environmental Document [Draft IS, NOI_NOA_Public notices, OPR Summary
    Form, Appx,]"), so it decides only for a title that says nothing on its
    own. Underscores count as spaces: titles are often file names
    ("Zona Gale Estates_NOC", "20260417-Summary_Form_Sartin Storage Yard")."""
    title = title.replace("_", " ")
    for kind, pattern in (("form", FORM_RE), ("notice", NOTICE_RE), ("document", DOCUMENT_RE), ("appendix", APPENDIX_RE)):
        if pattern.search(title):
            return kind, True
    if DOCUMENT_RE.search(group):
        return "document", False
    return ("form" if FORM_RE.search(group) else "appendix"), False


def labeled_rows(block) -> dict[str, list]:
    """{label: [value element, ...]} for one block of label/value rows."""
    out: dict[str, list] = {}
    for row in block.find_all("div", class_="row"):
        label = row.find("div", class_="document-label")
        value = row.find("div", class_="col-md-9")
        if label and value:
            out.setdefault(label.get_text(" ", strip=True), []).append(value)
    return out


def parse_filing_page(html: str, page_url: str) -> dict:
    """{"applicant": {...} or None, "attachments": [...]} from a filing's page."""
    soup = BeautifulSoup(html, "html.parser")
    applicant = None
    for block in soup.find_all("div", class_="document-padding"):
        rows = labeled_rows(block)
        types = " ".join(v.get_text(" ", strip=True) for v in rows.get("Contact Types", []))
        if "Project Applicant" in types:
            def value(label: str) -> str:
                return rows[label][0].get_text(" ", strip=True) if label in rows else ""
            applicant = {"name": value("Name"), "org": value("Agency Name"), "email": value("Email"), "phone": value("Phone")}
            break

    attachments = []
    heading = soup.find(lambda t: t.name == "h2" and t.get_text(strip=True) == "Attachments")
    container = heading.find_next_sibling("div") if heading else None
    if container:
        for row in container.find_all("div", class_="row"):
            label = row.find("div", class_="document-label")
            group = label.get_text(" ", strip=True) if label else ""
            for a in row.find_all("a", href=re.compile(r"/Attachment/")):
                badges = [b.get_text(strip=True) for b in a.find_all("span", class_="badge")]
                for b in a.find_all("span", class_="badge"):
                    b.extract()
                title = a.get_text(" ", strip=True).replace("\xa0", " ").strip()
                size = next((int(m.group(1)) for b in badges if (m := re.fullmatch(r"(\d+)\s*K", b))), None)
                file_type = next((b for b in badges if not re.fullmatch(r"\d+\s*K", b)), "")
                kind, named = attachment_kind(title, group)
                attachments.append({
                    "url": urljoin(page_url, a["href"]), "title": title, "group": group,
                    "file_type": file_type.upper(), "size_kb": size, "kind": kind, "named": named,
                })
    return {"applicant": applicant, "attachments": attachments}


def pick_primary(attachments: list[dict]) -> dict | None:
    """The best PDF: highest kind; within a kind, one whose own title says
    what it is ("NOP", "Draft MND") over one only placed there by its group
    ("Chp3 (Project Description)"); then the first listed. Never a form."""
    best = None
    for order, att in enumerate(attachments):
        if att["kind"] == "form" or (att["file_type"] and att["file_type"] != "PDF"):
            continue
        key = (KIND_RANK[att["kind"]], att["named"], -order)
        if best is None or key > best[0]:
            best = (key, att)
    return best[1] if best else None


def is_really_pdf(url: str) -> bool | None:
    """Reads only the first bytes: a PDF starts with "%PDF". None when the
    check couldn't be made at all (no connection), which is retried on the
    next run rather than recorded as "not a PDF"."""
    try:
        with get(url, timeout=PAGE_TIMEOUT, stream=True) as resp:
            if resp.status_code != 200:
                return False
            return resp.raw.read(5, decode_content=True).startswith(b"%PDF")
    except (requests.RequestException, urllib3.exceptions.HTTPError):
        return None


# --- ingest -----------------------------------------------------------------

def fetch_csv(start: date, end: date) -> list[dict]:
    rows: list[dict] = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + timedelta(days=CHUNK_DAYS - 1))
        resp = get(
            f"{BASE_URL}/Search",
            params={"StartRange": chunk_start.isoformat(), "EndRange": chunk_end.isoformat(), "OutputFormat": "CSV"},
            timeout=CSV_TIMEOUT,
        )
        resp.raise_for_status()
        try:
            text = resp.content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = resp.content.decode("cp1252", errors="replace")  # what CEQAnet actually sends
        chunk = list(csv.DictReader(io.StringIO(text)))
        print(f"  {chunk_start} to {chunk_end}: {len(chunk)} filing(s)", flush=True)
        rows += chunk
        chunk_start = chunk_end + timedelta(days=1)
    return rows


def city_municipality_ids(cur) -> dict[str, int]:
    return {name.lower(): mid for mid, name in cur.execute("SELECT id, name FROM municipalities WHERE state = 'California'")}


def save_filing(cur, row: dict, cities: dict[str, int]) -> tuple[int, bool]:
    """Returns (filing id, whether it's a lead). What its page said
    (applicant, attachments, PDF) is kept across runs."""
    actions, keywords, is_lead, reason = classify(row)
    agency = (row.get("Lead Agency Name") or "").strip()
    m = CITY_AGENCY_RE.match(agency)
    municipality_id = cities.get(m.group("name").strip().lower()) if m else None
    review_ends = parse_date(row.get("NOC Public Review End Date") or "") or parse_date(row.get("NOC State Review End Date") or "")
    cur.execute(
        """
        INSERT INTO ceqa_filings (portal_url, sch_number, doc_type, title, description, lead_agency, received,
                                  review_ends, cities, counties, parcels, actions, keywords, is_lead, lead_reason,
                                  municipality_id, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(portal_url) DO UPDATE SET
            doc_type=excluded.doc_type, title=excluded.title, description=excluded.description,
            lead_agency=excluded.lead_agency, received=excluded.received, review_ends=excluded.review_ends,
            cities=excluded.cities, counties=excluded.counties, parcels=excluded.parcels, actions=excluded.actions,
            keywords=excluded.keywords, is_lead=excluded.is_lead, lead_reason=excluded.lead_reason,
            municipality_id=excluded.municipality_id, raw_json=excluded.raw_json
        """,
        (
            row["Document Portal URL"].strip(), row["SCH Number"].strip(), (row.get("Document Type") or "").strip(),
            (row.get("Document Title") or "").strip(), (row.get("Document Description") or "").strip(), agency,
            parse_date(row.get("Received") or ""), review_ends, (row.get("Cities") or "").strip(),
            (row.get("Counties") or "").strip(), (row.get("Location Parcel Number") or "").strip(), ", ".join(actions),
            ", ".join(keywords), int(is_lead), reason, municipality_id, json.dumps(row),
        ),
    )
    filing_id = cur.execute("SELECT id FROM ceqa_filings WHERE portal_url = ?", (row["Document Portal URL"].strip(),)).fetchone()[0]
    return filing_id, is_lead


def fetch_details(cur, filing_id: int, portal_url: str, description: str) -> str:
    """Reads what a lead still needs: its page (applicant, attachments,
    primary PDF) unless that was read before, and its hearing date unless
    that was looked for before. Returns a short outcome for the log. All of
    the network work comes first and the writes after it, so the database
    is never held locked while waiting on CEQAnet — the crawler, the audit
    and the dashboard write to it too. A page that fails isn't recorded as
    read, so the next run tries it again."""
    page_known, hearing_checked = cur.execute(
        """
        SELECT details_fetched_at IS NOT NULL AND primary_pdf_url IS NOT NULL AND COALESCE(primary_pdf_verified, 0) = 1,
               COALESCE(hearing_checked, 0)
        FROM ceqa_filings WHERE id = ?
        """,
        (filing_id,),
    ).fetchone()
    if not page_known:
        hearing_checked = 0  # a re-read page may list notices the last read missed

    page = None
    if page_known:
        attachments = [
            {"url": u, "title": t, "kind": k, "size_kb": sz, "is_primary": ip}
            for u, t, k, sz, ip in cur.execute(
                "SELECT url, title, kind, size_kb, is_primary FROM ceqa_attachments WHERE filing_id = ?", (filing_id,)
            )
        ]
        primary = next((a for a in attachments if a["is_primary"]), None)
        verified = True
    else:
        try:
            resp = get(portal_url, timeout=PAGE_TIMEOUT)
        except requests.RequestException as e:
            return f"page failed ({type(e).__name__})"
        if resp.status_code != 200:
            return f"page failed ({resp.status_code})"
        page = parse_filing_page(resp.text, resp.url)
        attachments = page["attachments"]
        primary = pick_primary(attachments)
        verified = is_really_pdf(primary["url"]) if primary else None
    hearing, source = (None, None) if hearing_checked else hearing_from(description, attachments, primary)

    if page is not None:
        applicant = page["applicant"] or {}
        cur.execute("DELETE FROM ceqa_attachments WHERE filing_id = ?", (filing_id,))
        for att in attachments:
            cur.execute(
                """
                INSERT OR IGNORE INTO ceqa_attachments (filing_id, url, title, group_label, file_type, size_kb, kind, is_primary)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (filing_id, att["url"], att["title"], att["group"], att["file_type"], att["size_kb"], att["kind"], int(att is primary)),
            )
        cur.execute(
            """
            UPDATE ceqa_filings SET applicant_name = ?, applicant_org = ?, applicant_email = ?, applicant_phone = ?,
                has_private_applicant = ?,
                primary_pdf_url = ?, primary_pdf_title = ?, primary_pdf_verified = ?, details_fetched_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (applicant.get("name"), applicant.get("org"), applicant.get("email"), applicant.get("phone"),
             int(private_applicant(page["applicant"])),
             primary["url"] if primary else None, primary["title"] if primary else None,
             None if verified is None else int(verified), filing_id),
        )
    if not hearing_checked:
        cur.execute(
            "UPDATE ceqa_filings SET hearing_date = ?, hearing_source = ?, hearing_checked = 1 WHERE id = ?",
            (hearing.isoformat() if hearing else None, source, filing_id),
        )

    if not primary:
        outcome = f"no PDF among {len(attachments)} attachment(s)"
    else:
        note = {True: "", False: " (not a PDF!)", None: " (PDF check failed, retried next run)"}[verified]
        outcome = f"{primary['kind']} '{primary['title']}'{note}"
    if hearing:
        outcome += f"; hearing {hearing} ({source})"
    return outcome


STALE_REVIEW_DAYS = 60
STALE_UNDATED_DAYS = 90
DECIDED_REASON = "decided: its project has filed an exemption or determination since"
PROJECT_RECHECK_HOURS = 24


def close_finished(cur) -> None:
    """Closes leads that are no longer upcoming: their project has filed an
    exemption or determination since (it's been decided), their hearing
    date has passed, or, with no hearing found, their comment period ended
    long ago (or they have no dates at all and are months old)."""
    cur.execute(
        """
        UPDATE ceqa_filings SET is_lead = 0, lead_reason = ?
        WHERE is_lead = 1 AND EXISTS (
            SELECT 1 FROM ceqa_filings d
            WHERE d.sch_number = ceqa_filings.sch_number AND d.doc_type IN ('NOE', 'NOD') AND d.received >= ceqa_filings.received
        )
        """,
        (DECIDED_REASON,),
    )
    cur.execute("UPDATE ceqa_filings SET is_lead = 0, lead_reason = 'hearing date passed' WHERE is_lead = 1 AND hearing_date < date('now')")
    cur.execute(
        f"""
        UPDATE ceqa_filings SET is_lead = 0, lead_reason = 'comment period ended over {STALE_REVIEW_DAYS} days ago, no hearing named'
        WHERE is_lead = 1 AND hearing_date IS NULL AND review_ends < date('now', ?)
        """,
        (f"-{STALE_REVIEW_DAYS} days",),
    )
    cur.execute(
        f"""
        UPDATE ceqa_filings SET is_lead = 0, lead_reason = 'no dates, received over {STALE_UNDATED_DAYS} days ago'
        WHERE is_lead = 1 AND hearing_date IS NULL AND review_ends IS NULL AND received < date('now', ?)
        """,
        (f"-{STALE_UNDATED_DAYS} days",),
    )


def repick_primaries(cur) -> int:
    """Re-picks each read lead's primary PDF from its stored attachments
    with the current rules, no network. A changed pick is marked for its
    PDF check, which the run's reading pass then does. Returns how many
    changed."""
    changed = 0
    for (fid, current) in cur.execute(
        "SELECT id, primary_pdf_url FROM ceqa_filings WHERE is_lead = 1 AND details_fetched_at IS NOT NULL"
    ).fetchall():
        rows = cur.execute(
            "SELECT id, url, title, group_label, file_type, size_kb FROM ceqa_attachments WHERE filing_id = ? ORDER BY id",
            (fid,),
        ).fetchall()
        atts = []
        for aid, url, title, group, file_type, size in rows:
            kind, named = attachment_kind(title or "", group or "")
            atts.append({"id": aid, "url": url, "title": title, "file_type": file_type or "", "size_kb": size,
                         "kind": kind, "named": named})
        primary = pick_primary(atts)
        for att in atts:
            cur.execute("UPDATE ceqa_attachments SET kind = ?, is_primary = ? WHERE id = ?",
                        (att["kind"], int(att is primary), att["id"]))
        new_url = primary["url"] if primary else None
        if new_url != current:
            cur.execute(
                "UPDATE ceqa_filings SET primary_pdf_url = ?, primary_pdf_title = ?, primary_pdf_verified = NULL WHERE id = ?",
                (new_url, primary["title"] if primary else None, fid),
            )
            changed += 1
    return changed


def project_documents(sch_number: str) -> list[tuple[str, str | None]] | None:
    """(document type, date received) of every filing in a project, from its
    CEQAnet project page (/Project/<SCH number>); None when the page can't
    be read."""
    try:
        resp = get(f"{BASE_URL}/Project/{sch_number}", timeout=PAGE_TIMEOUT)
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    for table in BeautifulSoup(resp.text, "html.parser").find_all("table"):
        rows = table.find_all("tr")
        head = [c.get_text(" ", strip=True).lower() for c in rows[0].find_all(["th", "td"])] if rows else []
        if "type" not in head or "received" not in head:
            continue
        kind, received = head.index("type"), head.index("received")
        docs = []
        for tr in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
            if len(cells) > max(kind, received):
                docs.append((cells[kind].upper(), parse_date(cells[received])))
        return docs
    return None


def update_saved_leads(conn) -> None:
    """What can still be done when the filing search can't be read: since
    December 2026 CEQAnet's /Search sits behind a bot check, while its
    document and project pages stay open. Closes the leads whose hearing has
    passed or whose comments ended long ago, closes the ones whose project
    page now lists a notice of exemption or determination (the project has
    been decided, which the search would have shown), and reads the lead
    pages that weren't read yet. Each lead's pages are read at most once a
    day. New filings, and so new leads, only come with the search."""
    cur = conn.cursor()
    close_finished(cur)
    conn.commit()
    due = cur.execute(
        """
        SELECT id, sch_number, received, portal_url, COALESCE(description, ''),
               details_fetched_at IS NULL OR hearing_checked IS NULL OR primary_pdf_url IS NULL
                   OR COALESCE(primary_pdf_verified, 0) = 0
        FROM ceqa_filings
        WHERE is_lead = 1 AND (project_checked_at IS NULL OR project_checked_at < datetime('now', ?))
        ORDER BY received DESC
        """,
        (f"-{PROJECT_RECHECK_HOURS} hours",),
    ).fetchall()
    print(f"checking {len(due)} saved lead(s) not checked in the last {PROJECT_RECHECK_HOURS} hours", flush=True)
    decided = read = 0
    for fid, sch, received, portal_url, description, unread in due:
        # Network first, writes after, as in fetch_details: the database is
        # never held locked while waiting on CEQAnet.
        docs = project_documents(sch) if sch else None
        if docs and received and any(kind in ("NOE", "NOD") and when and when >= received for kind, when in docs):
            cur.execute("UPDATE ceqa_filings SET is_lead = 0, lead_reason = ?, project_checked_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (DECIDED_REASON, fid))
            conn.commit()
            decided += 1
            print(f"  {sch}: decided (a notice of exemption or determination is on its project page)", flush=True)
            continue
        if unread and portal_url:
            outcome = fetch_details(cur, fid, portal_url, description)
            read += 1
            print(f"  {sch}: read its page -> {outcome}", flush=True)
        if docs is not None or not sch:
            cur.execute("UPDATE ceqa_filings SET project_checked_at = CURRENT_TIMESTAMP WHERE id = ?", (fid,))
        conn.commit()
    close_finished(cur)
    conn.commit()
    upcoming = cur.execute("SELECT COUNT(*), SUM(hearing_date IS NOT NULL) FROM ceqa_filings WHERE is_lead = 1").fetchone()
    print(f"{decided} lead(s) closed as decided, {read} lead page(s) read; "
          f"{upcoming[0]} upcoming lead(s), {upcoming[1] or 0} with a hearing date", flush=True)


def run(conn, start: date, end: date, details: bool, refetch: bool = False) -> None:
    cur = conn.cursor()
    print(f"CEQAnet filings received {start} to {end}", flush=True)
    try:
        rows = fetch_csv(start, end)
    except requests.RequestException as e:
        status = getattr(e.response, "status_code", None)
        why = f"HTTP {status}" + (", a bot check" if status == 403 else "") if status else type(e).__name__
        print(f"the filing search can't be read ({why}), so no new filings this time; updating the saved leads instead", flush=True)
        if details:
            update_saved_leads(conn)
        else:
            close_finished(cur)
            conn.commit()
        return
    cities = city_municipality_ids(cur)
    saved: list[tuple[int, dict]] = []
    for row in rows:
        if not (row.get("Document Portal URL") or "").strip():
            continue
        filing_id, is_lead = save_filing(cur, row, cities)
        if is_lead:
            saved.append((filing_id, row))
    # Before any page is read, so none is fetched for a project already decided.
    close_finished(cur)
    repicked = repick_primaries(cur)
    conn.commit()
    if repicked:
        print(f"re-picked the PDF of {repicked} lead(s) under the current rules", flush=True)
    leads = [(fid, row) for fid, row in saved if cur.execute("SELECT is_lead FROM ceqa_filings WHERE id = ?", (fid,)).fetchone()[0]]
    print(f"saved {len(rows)} filing(s), {len(leads)} upcoming lead(s)", flush=True)
    if not details:
        return

    # Unread pages, leads whose PDF couldn't be confirmed (a connection
    # dropped mid-check, the pick turned out not to be a PDF, or none was
    # picked: the rules may have changed since), and leads whose hearing
    # date hasn't been looked for.
    pending = [
        (fid, row) for fid, row in leads
        if refetch or cur.execute(
            """
            SELECT details_fetched_at IS NULL OR hearing_checked IS NULL OR primary_pdf_url IS NULL
                OR COALESCE(primary_pdf_verified, 0) = 0
            FROM ceqa_filings WHERE id = ?
            """,
            (fid,),
        ).fetchone()[0]
    ]
    if refetch:
        cur.executemany("UPDATE ceqa_filings SET details_fetched_at = NULL, hearing_checked = NULL WHERE id = ?", [(f,) for f, _ in pending])
        conn.commit()
    print(f"reading {len(pending)} lead(s)", flush=True)
    for n, (fid, row) in enumerate(pending, 1):
        outcome = fetch_details(cur, fid, row["Document Portal URL"].strip(), row.get("Document Description") or "")
        conn.commit()
        print(f"  [{n}/{len(pending)}] {row['Document Type']} {row['Lead Agency Name']}: {row['Document Title'][:60]} -> {outcome}", flush=True)
    close_finished(cur)
    conn.commit()
    upcoming = cur.execute("SELECT COUNT(*), SUM(hearing_date IS NOT NULL) FROM ceqa_filings WHERE is_lead = 1").fetchone()
    print(f"{upcoming[0]} upcoming lead(s), {upcoming[1] or 0} with a hearing date", flush=True)


def default_start(cur) -> date:
    last = cur.execute("SELECT MAX(received) FROM ceqa_filings").fetchone()[0]
    if last:
        return date.fromisoformat(last) - timedelta(days=OVERLAP_DAYS)
    return date.today() - timedelta(days=FIRST_RUN_DAYS)


def report(conn, limit: int) -> None:
    cur = conn.cursor()
    total, leads, with_pdf, verified, with_applicant = cur.execute(
        """
        SELECT COUNT(*), SUM(is_lead), SUM(is_lead AND primary_pdf_url IS NOT NULL),
               SUM(is_lead AND primary_pdf_verified = 1), SUM(is_lead AND applicant_name IS NOT NULL AND applicant_name != '')
        FROM ceqa_filings
        """
    ).fetchone()
    print(f"{total} filings, {leads or 0} leads: {with_pdf or 0} with a primary PDF ({verified or 0} checked as PDF), "
          f"{with_applicant or 0} naming an applicant\n")
    print("why filings are or aren't leads:")
    for reason, n in cur.execute("SELECT lead_reason, COUNT(*) FROM ceqa_filings GROUP BY 1 ORDER BY 2 DESC"):
        print(f"  {n:6}  {reason}")
    print("\nleads by keyword:")
    counts: dict[str, int] = {}
    for (keywords,) in cur.execute("SELECT keywords FROM ceqa_filings WHERE is_lead = 1"):
        for keyword in (keywords or "").split(", "):
            if keyword:
                counts[keyword] = counts.get(keyword, 0) + 1
    for keyword, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {keyword:20} {n}")
    unread = cur.execute("SELECT COUNT(*) FROM ceqa_filings WHERE is_lead = 1 AND details_fetched_at IS NULL").fetchone()[0]
    if unread:
        print(f"\n({unread} lead page(s) not read yet: no applicant or PDF for those until the next run reads them)")
    # Hearing set, then comments still open, then comments closed with the
    # hearing not announced yet; soonest first within each.
    groups = {0: "hearing scheduled", 1: "comment period open", 2: "comments closed, hearing not announced yet", 3: "no dates"}
    shown_group = None
    for row in cur.execute(
        """
        SELECT CASE WHEN hearing_date IS NOT NULL THEN 0 WHEN review_ends >= date('now') THEN 1
                    WHEN review_ends IS NOT NULL THEN 2 ELSE 3 END AS grp,
               hearing_date, hearing_source, review_ends, doc_type, lead_agency, title, keywords,
               applicant_org, applicant_name, primary_pdf_title, primary_pdf_url
        FROM ceqa_filings WHERE is_lead = 1
        ORDER BY grp, COALESCE(hearing_date, review_ends, received), id LIMIT ?
        """,
        (limit,),
    ):
        grp, hearing, source, review_ends, doc_type, agency, title, keywords, org, name, pdf_title, pdf_url = row
        if grp != shown_group:
            print(f"\n{groups[grp]}:")
            shown_group = grp
        when = f"hearing {hearing}" if hearing else (f"comments close {review_ends}" if review_ends else "")
        print(f"  {when:25} {doc_type:4} {agency[:26]:26} {title[:52]:52} [{keywords}]")
        print(f"      applicant: {(org or name or '-')[:50]}   pdf: {pdf_title or '-'} {pdf_url or ''}"
              + (f"   (hearing from: {source[:40]})" if hearing else ""))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, help="Ingest filings received in the last N days")
    parser.add_argument("--since", type=date.fromisoformat, help="First received date (YYYY-MM-DD)")
    parser.add_argument("--until", type=date.fromisoformat, help="Last received date (default today)")
    parser.add_argument("--no-details", action="store_true", help="Skip reading lead filing pages (no PDFs or applicants)")
    parser.add_argument("--refetch", action="store_true", help="Re-read lead filing pages already read")
    parser.add_argument("--report", action="store_true", help="Summarize the leads already ingested; no network")
    parser.add_argument("--limit", type=int, default=100, help="Leads to list in --report (default 100)")
    args = parser.parse_args()

    conn = get_connection()
    try:
        if args.report:
            report(conn, args.limit)
            return
        end = args.until or date.today()
        if args.since:
            start = args.since
        elif args.days:
            start = end - timedelta(days=args.days)
        else:
            start = default_start(conn.cursor())
        run(conn, start, end, details=not args.no_details, refetch=args.refetch)
    finally:
        conn.close()


if __name__ == "__main__":
    main()

"""
Reads the PDFs for a date (or a range) and writes what's in them to a
Markdown file, plus the same as JSON for anything that wants structured
data.

Which documents:
  - town packets (packets table) whose meeting is on those dates, and
  - upcoming CEQAnet leads (ceqa_filings) whose hearing is on those dates,
    or, with no hearing date found, whose comment period closes then
    (marked as such).
  - or one document given with --url.

For each, its text is read (PDF text layer, Word file, or HTML page; a
scanned PDF has none). By default Claude then reads it (EXTRACT_MODEL in
.env, Claude Haiku 5.5 unless set; needs ANTHROPIC_API_KEY) and returns one item per
application: applicants, owners, site addresses, parcel numbers, case
numbers, application type, the request and its hearing date, each kept
with its own item. A scanned PDF goes to Haiku as the PDF, so its pages are
read too. Each run prints the tokens used and what they cost.

The pattern rules always run as well, and are what the Markdown shows when
Claude isn't set up, fails on a document, or --engine rules is given: the
same fields by pattern, plus the text around each applicant or owner
mention so a reader can check them. Either way, treat the fields as leads
to confirm against the PDF, which is linked.

Only applications with an applicant-side email are written out: the
applicant's, the owner's, or that of someone acting for them (agent,
attorney, engineer, contractor), never a public body's (.gov, xx.us,
cityof...). A CEQAnet filing's register email counts. A document whose text
holds no such email at all isn't sent to Claude; a scanned one still is,
since only Claude can read its pages.

Each document is read once: its result is stored in the extractions table
and reused by later runs at no cost (see ExtractionStore), unless the town
has replaced the file at the same address or --refresh is given.

For a CEQA lead, the small notice goes first (it names the hearing and
often the applicant), then the main document only if it's under
MAX_PRIMARY_KB, so a 100 MB initial study isn't downloaded for this. Its
CEQAnet record adds the applicant contact, parcels and description.

    python src/extract_details.py --date 2026-12-10
    python src/extract_details.py --from 2026-12-01 --to 2026-12-31
    python src/extract_details.py --url https://example.gov/agenda.pdf
    python src/extract_details.py --date 2026-12-10 --out my-file.md   # default: data/extracts/

Output lands in data/extracts/ (not committed: it names applicants). Running
the same dates again never overwrites: it writes <dates>_2.md (then _3, ...)
holding only the applications no earlier run of those dates reported, or
nothing at all when there's nothing new.
"""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import redirect_console_if_headless
redirect_console_if_headless("extract_engine.log")

import logging
import warnings

import requests
from pypdf import PdfReader, PdfWriter

import crawl_sites as cs
import ingest_ceqanet as ic
from db import DATA_DIR, get_connection
from pdf_review import ANY_EMAIL_RE, GOVERNMENT_CONTACT_RE, applicant_side_emails, document_text, fetch_pdf_bytes

warnings.filterwarnings("ignore")
logging.getLogger("pypdf").setLevel(logging.ERROR)  # malformed-PDF chatter

EXTRACTS_DIR = DATA_DIR / "extracts"
MAX_PRIMARY_KB = 10_000
MAX_NOTICE_KB = ic.MAX_NOTICE_KB
MAX_LIST = 8          # values kept per field
MAX_MENTIONS = 6      # applicant/owner excerpts kept per document
MENTION_CHARS = 260

# --- field patterns -----------------------------------------------------------

# The value after a label runs to the end of its line, or the next label.
# A value stops before the next label ("Fleming Project Address: 2 Vineyard
# Circle" -> "Fleming"), so it doesn't swallow that label's value either.
_LABEL = (
    r"(?:(?:Project|Property|Site|Mailing|Business|Home|Proposed|Owner'?s?|Applicant'?s?)\s+)?"
    r"(?:Address|Phone|Telephone|E-?mail|Owner|Applicant|Agent|Representative|Location|Zoning|Zone|APN|Parcel|Project"
    r"|Description|Request|Permit\s+(?:Number|No)|Case\s+(?:Number|No)|Map|Lot|Name)\b\.?\s*[:#]"
)
_VALUE = rf"[ \t]*[:\-–][ \t]*(?P<val>(?:(?!\s+{_LABEL})[^\n:]){{2,160}})"
APPLICANT_LABEL_RE = re.compile(
    r"\b(?:applicant(?:'s)?(?:\s+name)?|owner\s*/\s*applicant|applicant\s*/\s*owner|petitioner|appellant|licensee"
    r"|d/b/a|doing\s+business\s+as)" + _VALUE,
    re.I,
)
# "the application of Jane Doe for a variance", "petition of Acme LLC, ..."
APPLICATION_OF_RE = re.compile(
    r"\b(?:application|petition|appeal|request)\s+(?:of|by|from)\s+(?P<val>[A-Z][^,;:\n()]{2,80}?)"
    r"(?=\s*(?:,|;|\(|\bfor\b|\bto\b|\bat\b|\bon\b|\bregarding\b|\bseeking\b|\n|$))",
)
# "The applicant, Allen Edwards has submitted ...", "Trumark Homes (Applicant) proposes ..."
APPLICANT_PHRASE_RE = re.compile(
    r"\b[Tt]he\s+(?:project\s+)?applicant,\s+(?P<val>[A-Z][\w.&'\- ]{2,60}?),?\s+(?=has|is|proposes|requests|seeks|submitted|wishes|would)"
    r"|(?P<val2>[A-Z][\w&',\- ]{2,60}?)\s*\((?i:the\s+)?(?i:project\s+)?(?i:applicant)\)",
)
OWNER_LABEL_RE = re.compile(r"\b(?:property\s+owner|owner\s+of\s+record|owner(?:'s)?(?:\s+name)?)" + _VALUE, re.I)
# Not a bare "Location:", which is usually where the meeting is held.
ADDRESS_LABEL_RE = re.compile(r"\b(?:project|property|site|subject|premises)\s+(?:address|location)" + _VALUE, re.I)
STREET_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Boulevard|Blvd|Way|Court|Ct|Circle|Cir|Place|Pl|Highway|Hwy"
    r"|Parkway|Pkwy|Terrace|Ter|Trail|Trl|Turnpike|Tpke|Square|Sq|Loop|Path|Pike|Row|Alley)"
)
STREET_ADDRESS_RE = re.compile(
    rf"\b\d{{1,6}}(?:-\d{{1,5}})?\s+(?:[NSEW]\.?\s+)?(?:[A-Z][A-Za-z0-9'.\-]*\s+){{1,4}}{STREET_SUFFIX}\b\.?"
)
PARCEL_RE = re.compile(
    r"\b(?:APNs?|A\.P\.N\.?|Assessor'?s?\s+Parcel(?:\s+(?:No\.?|Numbers?|#))?|Parcel\s+(?:ID|No\.?|Numbers?|#)"
    r"|Map\s*/\s*(?:Block\s*/\s*)?Lot|Tax\s+Map(?:\s+No\.?)?)\s*[:#]?\s*(?P<val>\d[\d\-.\s/,&]{4,60}\d)",
    re.I,
)
# Labeled ids ("Case No. 26-37", "Permit Number: 2026-V03") and the usual
# planning case prefixes ("CUP2026-0011", "PLN23-079", "ZBA 2026-V03").
CASE_LABEL_RE = re.compile(
    r"\b(?:case|file|permit|application|project|petition|appeal|record|docket)\s*(?:no\.?|number|#|id)\s*[:#]?\s*"
    r"(?P<val>[A-Z0-9][A-Z0-9\-./]{1,24}\d[A-Z0-9\-./]*)",
    re.I,
)
CASE_CODE_RE = re.compile(
    r"\b(?:CUP|PLN|PA|ZBA|BZA|SPR|TPM|TTM|VTTM|VAR|CDP|SDP|PUD|ZC|ZTA|GPA|DR|MUP|SUP|ZP|PL|ENV|ZA|LLA|PP|PLD|MS|SP|TM)"
    r"[\s\-#]?\d{2,4}(?:[\-.]\d{1,5}){0,2}\b"
)
TIME_RE = re.compile(r"\b(?:at\s+)?(\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?))", re.I)
# The domain ends at a known suffix, so a word the PDF ran into it stays out:
# "Info@King-Engineering-Inc.comAuburn" is "Info@King-Engineering-Inc.com".
EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.(?i:com|org|net|gov|us|edu|info|biz|io|co|ca\.gov|ca\.us)(?![a-z0-9])"
)
PHONE_RE = re.compile(r"\(?\b\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}\b")
# From the start of the sentence, but not across a label ("Proposed
# Project: The applicant is seeking ..." starts at "The applicant").
REQUEST_RE = re.compile(
    r"[^.:\n]{0,160}\b(?:request(?:s|ing)?\s+(?:approval|a|an|to|for|permission)|propos(?:es|ed|ing)\s+to|seek(?:s|ing)\s+"
    r"(?:approval|a|an|to)|application\s+for|to\s+allow|to\s+construct|to\s+operate|to\s+convert)\b[^.\n]{0,260}",
    re.I,
)
MENTION_RE = re.compile(r"\b(?:applicants?|owners?|petitioners?|appellants?|licensees?|application\s+(?:for|of|by))\b", re.I)


# Where one labeled value runs into the next label: "Karen Fleming Project
# Address: 2 Vineyard Circle" ends before "Project Address".
NEXT_LABEL_RE = re.compile(
    r"\s+(?:(?:Project|Property|Site|Mailing|Business|Home|Proposed|Owner'?s?|Applicant'?s?)\s+)?"
    r"(?:Address|Phone|Telephone|E-?mail|Owner|Applicant|Agent|Representative|Location|Zoning|Zone|APN|Parcel|Project"
    r"|Description|Request|Permit\s+(?:Number|No)|Case\s+(?:Number|No)|Map|Lot)\b\.?\s*[:#]",
    re.I,
)


def _clean(value: str, max_len: int = 120, split_labels: bool = True) -> str:
    value = re.sub(r"\s+", " ", value).strip(" .,;:-–")
    if split_labels:
        value = NEXT_LABEL_RE.split(value, maxsplit=1)[0].strip(" .,;:-–")
    return value[:max_len]


_APPLICANT_LEAD_IN_RE = re.compile(r"^(?:the\s+)?(?:project\s+)?applicant(?:\s+for\s+the\s+(?:proposed\s+)?project)?\s+is\s+", re.I)
_ADDRESS_START_RE = re.compile(r"\s+\d{3,6}\s+[A-Z][a-z]")


def _clean_party(value: str) -> str:
    """A name only: "The Applicant for the proposed Project is Craig Gardner,
    Copart, Inc. 14185 Dallas Parkway" -> "Craig Gardner, Copart, Inc"."""
    value = _APPLICANT_LEAD_IN_RE.sub("", _clean(value))
    value = _ADDRESS_START_RE.split(value, maxsplit=1)[0]
    return value.strip(" .,;:-–")


def _parcel_key(value: str) -> str:
    return re.sub(r"\D", "", value)


def _unique_parcels(values) -> list[str]:
    """OCR splits parcel numbers ("3170-0 15-006", "3170- 015-006"): one each,
    by its digits, spaces taken out."""
    out, seen = [], set()
    for v in values:
        v = re.sub(r"\s+", "", _clean(v)).strip(",&")
        key = _parcel_key(v)
        if len(key) < 6 or key in seen:
            continue
        seen.add(key)
        out.append(v)
    return out[:MAX_LIST]


def _unique(values, limit=MAX_LIST, max_len: int = 120, split_labels: bool = True) -> list[str]:
    """Distinct values, dropping one already contained in another ("2
    Vineyard Circle" beside "2 Vineyard Circle, Sagamore Beach, MA")."""
    cleaned = [_clean(v, max_len, split_labels) for v in values]
    cleaned = [v for v in cleaned if len(v) >= 3]
    out: list[str] = []
    for v in sorted(dict.fromkeys(cleaned), key=len, reverse=True):
        if not any(v.lower() in kept.lower() for kept in out):
            out.append(v)
    # Back in the order they appeared.
    out.sort(key=lambda v: cleaned.index(v))
    return out[:limit]


def extract_fields(text: str) -> dict:
    """The fields pulled out of one document's text."""
    # Read as one line: PDFs break lines mid-name ("Karen Louise / Fleming"),
    # and a value ends at the next label instead (see NEXT_LABEL_RE).
    one_line = " ".join(text.split())
    applicants = [m.group("val") for m in APPLICANT_LABEL_RE.finditer(one_line)]
    applicants += [m.group("val") or m.group("val2") for m in APPLICANT_PHRASE_RE.finditer(one_line)]
    applicants += [m.group("val") for m in APPLICATION_OF_RE.finditer(one_line)]
    applicants = [_clean_party(a) for a in applicants]
    owners = [_clean_party(m.group("val")) for m in OWNER_LABEL_RE.finditer(one_line)]
    addresses = [m.group("val") for m in ADDRESS_LABEL_RE.finditer(one_line)]
    addresses += [m.group(0) for m in STREET_ADDRESS_RE.finditer(one_line)]
    parcels = [m.group("val") for m in PARCEL_RE.finditer(one_line)]
    cases = [m.group("val") for m in CASE_LABEL_RE.finditer(one_line)] + [m.group(0) for m in CASE_CODE_RE.finditer(one_line)]

    mentions, emails, phones = [], [], []
    for m in MENTION_RE.finditer(one_line):
        start = max(0, m.start() - 80)
        window = one_line[start: m.end() + MENTION_CHARS - 80]
        if not any(window[:60] in prior for prior in mentions):
            mentions.append(window)
        nearby = one_line[max(0, m.start() - 300): m.end() + 300]
        emails += EMAIL_RE.findall(nearby)
        phones += PHONE_RE.findall(nearby)
        if len(mentions) >= MAX_MENTIONS:
            break

    hearing = ic.find_hearing_date(one_line)
    hearing_time = None
    if hearing:
        # The time printed right after the hearing date: "December 7, 2026 at 7:00 PM".
        for d in ic.DATE_IN_TEXT_RE.finditer(one_line):
            if ic._parse_text_date(d.group(0)) == hearing:
                t = TIME_RE.search(one_line[d.end(): d.end() + 60])
                if t:
                    hearing_time = t.group(1)
                    break
    return {
        "applicants": _unique(applicants),
        "owners": _unique(owners),
        "addresses": _unique(addresses),
        "parcels": _unique_parcels(parcels),
        "case_numbers": _unique(cases),
        "requests": _unique((m.group(0) for m in REQUEST_RE.finditer(one_line)), limit=3, max_len=400, split_labels=False),
        "emails_near_applicant": _unique(emails),
        "phones_near_applicant": _unique(phones),
        "hearing_date_in_text": hearing.isoformat() if hearing else None,
        "hearing_time_in_text": hearing_time,
        "mentions": mentions[:MAX_MENTIONS],
        "text_chars": len(one_line),
    }


def merge(into: dict, more: dict) -> dict:
    """Adds one more text's fields to a document's, keeping the first value
    of single fields and the distinct values of lists."""
    for key, value in more.items():
        if key == "mentions":
            kept = into.setdefault("mentions", [])
            for m in value:
                if len(kept) < MAX_MENTIONS and not any(m[:60] in k for k in kept):
                    kept.append(m)
        elif key == "requests":
            into[key] = _unique(into.get(key, []) + value, limit=3, max_len=400, split_labels=False)
        elif key == "parcels":
            into[key] = _unique_parcels(into.get(key, []) + value)
        elif isinstance(value, list):
            into[key] = _unique(into.get(key, []) + value)
        elif into.get(key) in (None, 0, "") and value:
            into[key] = value
    return into


# --- documents -----------------------------------------------------------------

def read_url(url: str, max_kb: int | None = None) -> tuple[bytes | None, str, str]:
    """(the file, its text, note). Town sites go through the crawler's
    client order and CivicPlus spacing; CEQAnet through the ingester's
    one-a-second limit. The file itself is kept for Haiku, which reads a
    scanned PDF's pages where there's no text layer."""
    if url.startswith(ic.BASE_URL):
        limit = (max_kb or MAX_PRIMARY_KB) * 1024
        try:
            with ic.get(url, timeout=ic.PAGE_TIMEOUT, stream=True) as resp:
                if resp.status_code != 200:
                    return None, "", f"download failed ({resp.status_code})"
                content = resp.raw.read(limit + 1, decode_content=True)
        except Exception as e:  # requests' and urllib3's own errors alike
            return None, "", f"download failed ({type(e).__name__})"
        if len(content) > limit:
            return None, "", f"skipped: over {limit // 1024 // 1000} MB"
    else:
        cs.wait_for_civicplus_slot(url)
        content = fetch_pdf_bytes(url, clients=cs.client_order(url))
        if content is None:
            return None, "", "download failed"
        if max_kb and len(content) > max_kb * 1024:
            return None, "", f"skipped: over {max_kb // 1000} MB"
    text = document_text(content)
    return content, text, "" if text.strip() else "no text layer (scanned or an image)"


def packet_documents(conn, start: date, end: date) -> list[dict]:
    rows = conn.execute(
        """
        SELECT p.meeting_date, p.board_type, p.title, p.url, p.applicant_mention, m.name, m.state
        FROM packets p JOIN municipalities m ON m.id = p.municipality_id
        WHERE p.meeting_date BETWEEN ? AND ? ORDER BY p.meeting_date, m.state, m.name
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return [
        {"source": "town packet", "date": d, "date_kind": "meeting", "board": board, "title": title, "url": url,
         "place": f"{name}, {state}", "known": {"applicant_mention": mention}}
        for d, board, title, url, mention, name, state in rows
    ]


def ceqa_documents(conn, start: date, end: date) -> list[dict]:
    rows = conn.execute(
        """
        SELECT f.id, f.hearing_date, f.review_ends, f.doc_type, f.keywords, f.title, f.lead_agency, f.portal_url,
               f.primary_pdf_url, f.primary_pdf_title, f.applicant_org, f.applicant_name, f.applicant_email,
               f.applicant_phone, f.parcels, f.cities, f.description
        FROM ceqa_filings f
        WHERE f.is_lead = 1 AND (f.hearing_date BETWEEN ? AND ? OR (f.hearing_date IS NULL AND f.review_ends BETWEEN ? AND ?))
        ORDER BY COALESCE(f.hearing_date, f.review_ends), f.lead_agency
        """,
        (start.isoformat(), end.isoformat(), start.isoformat(), end.isoformat()),
    ).fetchall()
    docs = []
    for (fid, hearing, review_ends, doc_type, keywords, title, agency, portal, pdf_url, pdf_title, org, name, email,
         phone, parcels, cities, description) in rows:
        notices = conn.execute(
            "SELECT url, title, size_kb FROM ceqa_attachments WHERE filing_id = ? AND kind = 'notice' ORDER BY id", (fid,)
        ).fetchall()
        docs.append({
            "source": f"CEQAnet {doc_type}", "date": hearing or review_ends,
            "date_kind": "hearing" if hearing else "comments close", "board": keywords, "title": title,
            "url": pdf_url, "pdf_title": pdf_title, "portal_url": portal, "place": agency,
            "notices": [{"url": u, "title": t, "size_kb": s} for u, t, s in notices],
            "known": {"applicant": org or name, "applicant_contact": name if org and name else None,
                      "applicant_email": email, "applicant_phone": phone, "parcels": parcels, "cities": cities,
                      "description": description},
        })
    return docs


def download_files(doc: dict) -> tuple[list[dict], list[dict]]:
    """(files, sources): a document's notices and main file, each
    downloaded once."""
    sources: list[dict] = []
    files: list[dict] = []
    for notice in doc.get("notices", []):
        if (notice["size_kb"] or 0) > MAX_NOTICE_KB:
            continue
        content, text, note = read_url(notice["url"], MAX_NOTICE_KB)
        sources.append({"title": notice["title"], "url": notice["url"], "note": note})
        files.append({"title": notice["title"], "content": content, "text": text})
    if doc.get("url"):
        title = doc.get("pdf_title") or doc["title"]
        content, text, note = read_url(doc["url"], MAX_PRIMARY_KB if doc["source"].startswith("CEQAnet") else None)
        sources.append({"title": title, "url": doc["url"], "note": note})
        files.append({"title": title, "content": content, "text": text})
    return files, sources


def analyze(doc: dict, files: list[dict], sources: list[dict], claude: "ClaudeExtractor | None") -> dict:
    """The pattern rules always run on the files, and Claude too when it's
    on (the Markdown prefers its items). Returns only what was found, not
    the document's own details, so it can be stored and reused."""
    fields: dict = {}
    for f in files:
        merge(fields, extract_fields(f["text"] or ""))
    if doc["source"].startswith("CEQAnet") and doc["known"].get("description"):
        merge(fields, extract_fields(doc["known"]["description"]))
    notes = [f"{s['title']}: {s['note']}" for s in sources if s["note"]]
    found = {"fields": fields, "read": sources, "notes": notes}
    if claude is not None and not may_have_applicant_email(doc, files):
        # Stored like a read with nothing in it, so it isn't checked again
        # until the town replaces the file.
        found.update(ai={"document_kind": "", "board": "", "meeting_date": "", "meeting_time": "", "items": []},
                     ai_model=claude.model)
        notes.append(NO_EMAIL_NOTE)
    elif claude is not None:
        ai, usage, note = claude.extract(doc, files)
        found.update(ai=ai, ai_usage=usage, ai_model=claude.model)
        if note:
            notes.append(f"{claude.name}: {note}")
    return found


def extract_document(doc: dict, claude: "ClaudeExtractor | None" = None) -> dict:
    """Downloads and reads one document, with no stored result involved."""
    files, sources = download_files(doc)
    return {**doc, **analyze(doc, files, sources, claude)}


# --- remembering what's been read -------------------------------------------------

def doc_key(doc: dict) -> str:
    """A CEQAnet filing is its record; anything else is its address."""
    return doc.get("portal_url") or doc.get("url") or doc["title"]


def content_hash(files: list[dict]) -> str:
    h = hashlib.sha256()
    for f in files:
        h.update((f["title"] or "").encode())
        h.update(f["content"] or b"")
    return h.hexdigest()


def remote_fingerprint(url: str) -> str | None:
    """What the server says about a file without sending it (ETag, last
    change, size), or None if it says nothing useful. Read the way the
    crawler reads that site."""
    cs.wait_for_civicplus_slot(url)
    for headers in cs.client_order(url):
        try:
            resp = requests.head(url, headers=headers, timeout=cs.REQUEST_TIMEOUT, allow_redirects=True)
        except requests.RequestException:
            continue
        if resp.status_code in cs.BLOCKED_STATUSES:
            continue
        if resp.status_code != 200:
            return None
        parts = [resp.headers.get(h, "") for h in ("ETag", "Last-Modified", "Content-Length")]
        return "|".join(parts) if any(parts) else None
    return None


class ExtractionStore:
    """Results by document and model, so a document is read once. A CEQAnet
    attachment never changes at its address, so its stored result is
    always reused. A town's packet can be replaced at the same address (an
    amended agenda): the server's fingerprint is checked first, and if it
    differs or says nothing, the file is downloaded and its bytes compared
    before anything is sent to Claude again."""

    def __init__(self, conn, model: str, refresh: bool = False) -> None:
        self.conn = conn
        self.model = model
        self.refresh = refresh
        self.counts = {"reused": 0, "unchanged": 0, "read": 0, "changed": 0}

    def get(self, doc: dict, claude: "ClaudeExtractor | None") -> tuple[dict, str]:
        """(the document with what's in it, a short note for the log)."""
        key = doc_key(doc)
        row = None if self.refresh else self.conn.execute(
            "SELECT fingerprint, content_hash, result_json, extracted_at FROM extractions WHERE doc_key = ? AND model = ?",
            (key, self.model),
        ).fetchone()
        fingerprint = None
        if row:
            stored_fp, stored_hash, result_json, extracted_at = row
            if doc["source"].startswith("CEQAnet"):
                self.counts["reused"] += 1
                return self._reused(doc, result_json, extracted_at), f"already extracted {extracted_at[:16]}, reused"
            fingerprint = remote_fingerprint(doc["url"]) if doc.get("url") else None
            if fingerprint and fingerprint == stored_fp:
                self.counts["reused"] += 1
                return self._reused(doc, result_json, extracted_at), f"already extracted {extracted_at[:16]}, unchanged"
        elif doc.get("url") and not doc["source"].startswith("CEQAnet"):
            fingerprint = remote_fingerprint(doc["url"])

        files, sources = download_files(doc)
        digest = content_hash(files)
        if row and digest == row[1]:
            # Same bytes after all (the server's fingerprint just varies):
            # keep the stored result and remember the new fingerprint.
            self.conn.execute("UPDATE extractions SET fingerprint = ? WHERE doc_key = ? AND model = ?",
                              (fingerprint, key, self.model))
            self.conn.commit()
            self.counts["unchanged"] += 1
            return self._reused(doc, row[2], row[3]), f"already extracted {row[3][:16]}, same file"

        found = analyze(doc, files, sources, claude)
        self.counts["changed" if row else "read"] += 1
        # A failed Claude read (no key, API down, declined) isn't stored,
        # so the next run tries again.
        if claude is None or found.get("ai") is not None:
            usage = found.get("ai_usage") or {}
            self.conn.execute(
                """
                INSERT INTO extractions (doc_key, model, fingerprint, content_hash, result_json, input_tokens, output_tokens)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_key, model) DO UPDATE SET fingerprint=excluded.fingerprint, content_hash=excluded.content_hash,
                    result_json=excluded.result_json, input_tokens=excluded.input_tokens,
                    output_tokens=excluded.output_tokens, extracted_at=CURRENT_TIMESTAMP
                """,
                (key, self.model, fingerprint, digest, json.dumps(found, default=str),
                 usage.get("input_tokens", 0), usage.get("output_tokens", 0)),
            )
            self.conn.commit()
        return {**doc, **found}, ("changed since last time, read again" if row else "")

    @staticmethod
    def _reused(doc: dict, result_json: str, extracted_at: str) -> dict:
        found = json.loads(result_json)
        found["notes"] = list(found.get("notes") or []) + [f"Extracted earlier ({extracted_at[:16]} UTC); unchanged since."]
        # Tokens were paid for then, not now.
        found["ai_usage_then"] = found.pop("ai_usage", None)
        return {**doc, **found, "reused": True}


# --- Claude ----------------------------------------------------------------------

# Set in .env: EXTRACT_MODEL picks the model, EXTRACT_EFFORT how hard it
# thinks (low, medium, high; "none" sends no effort, for older models).
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_EFFORT = "low"
AI_MAX_TOKENS = 8000
# $ per million tokens (input, output) for prompts up to 100K tokens, which
# the caps below keep to; a model not listed shows tokens without a cost.
MODEL_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
MODEL_NAMES = {"claude-haiku-5-5": "Claude Haiku 5.5", "claude-sonnet-5-5": "Claude Sonnet 5.5",
               "claude-opus-5-5": "Claude Opus 5.5"}
# These can hand a declined request to another model within the same call;
# Haiku can't, so a decline there is just noted.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1"}
AI_MAX_CHARS = 120_000          # about 30K tokens of text per document
AI_MAX_SCANNED_PAGES = 40       # page images sent for a PDF with no text layer
AI_MAX_PDF_BYTES = 20 * 1024 * 1024
_STRINGS = {"type": "array", "items": {"type": "string"}}
AI_SCHEMA = {
    "type": "object",
    "properties": {
        "document_kind": {"type": "string", "description": "agenda, hearing notice, staff report, packet, "
                                                         "environmental document, minutes, or other"},
        "board": {"type": "string", "description": "The body holding the meeting or hearing, as named"},
        "meeting_date": {"type": "string", "description": "YYYY-MM-DD, or empty"},
        "meeting_time": {"type": "string", "description": "As printed, e.g. 7:00 PM, or empty"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "applicants": _STRINGS,
                    "owners": _STRINGS,
                    "site_addresses": _STRINGS,
                    "parcel_numbers": _STRINGS,
                    "case_numbers": _STRINGS,
                    "application_types": _STRINGS,
                    "request": {"type": "string"},
                    "hearing_date": {"type": "string"},
                    "applicant_contacts": _STRINGS,
                },
                "required": ["title", "applicants", "owners", "site_addresses", "parcel_numbers", "case_numbers",
                             "application_types", "request", "hearing_date", "applicant_contacts"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["document_kind", "board", "meeting_date", "meeting_time", "items"],
    "additionalProperties": False,
}

AI_SYSTEM = """You read US municipal planning, zoning and licensing documents (agendas, hearing notices, staff reports, meeting packets, and California CEQA environmental documents) and list the applications in them.

Return one item for each agenda item or hearing that concerns a specific application: a variance, special or conditional use permit, rezone, subdivision or map, site plan or design review, general or specific plan amendment, liquor or other license, appeal, and the like. Leave out routine business with no application, such as approving minutes, public comment, election of officers or general discussion.

For each item, give only what the document states, and leave a field empty rather than guess:
- applicants: the person or company asking for the approval, plus an agent or representative named as acting for them.
- owners: the property owner, when named separately from the applicant.
- site_addresses: the project site, not city hall, the meeting place, or someone's mailing address.
- parcel_numbers and case_numbers: as printed (APN, map/lot, permit, case, or file numbers). A State Clearinghouse (SCH) number is not a case number.
- application_types: short names such as "variance", "special permit", "rezone".
- request: one or two plain sentences on what is being asked.
- hearing_date: YYYY-MM-DD of the public hearing or board meeting where the item will be decided or considered. Not a comment deadline, a review period, or a CEQA scoping meeting; leave it empty if no such date is given.
- applicant_contacts: every email address and phone number given for the applicant, the owner, or someone acting for them (agent, attorney, engineer, architect, contractor), as printed. Include a handwritten one only when every character is legible. Never the city's, county's or lead agency's own contacts, such as a planner's email.

Board members, city staff and the consultants who prepared a document are not applicants. If the document concerns no application at all, return an empty items list."""


def register_email(doc: dict) -> list[str]:
    """A CEQAnet filing's applicant email, from the state register."""
    return applicant_side_emails([doc.get("known", {}).get("applicant_email") or ""])


NO_EMAIL_NOTE = "no applicant email anywhere in the text, so not sent to Claude"


def may_have_applicant_email(doc: dict, files: list[dict]) -> bool:
    """False only when every file has a text layer and none of it holds a
    non-government email: Claude can't find an email that isn't there. A
    scanned file can't be checked this way, so it still goes to Claude,
    which reads its pages."""
    if register_email(doc):
        return True
    read = [f for f in files if f["content"] is not None or (f["text"] or "").strip()]
    if any(not (f["text"] or "").strip() for f in read):
        return True
    return bool(applicant_side_emails(f["text"] for f in read))


def with_emailed_applicants(result: dict) -> dict | None:
    """The result cut down to the applications that have an applicant-side
    email, each with it under "emails"; None when no application has one.
    A CEQAnet filing is one project, so its register email counts for each
    of its items."""
    from_register = register_email(result)
    if result.get("ai") is not None:
        items = []
        for item in result["ai"].get("items") or []:
            emails = applicant_side_emails(item.get("applicant_contacts")) or from_register
            if emails:
                items.append({**item, "emails": emails})
        if not items:
            return None
        return {**result, "ai": {**result["ai"], "items": items}}
    emails = applicant_side_emails((result.get("fields") or {}).get("emails_near_applicant")) or from_register
    return {**result, "emails": emails} if emails else None


# --- runs of the same dates ---------------------------------------------------------

def _norm(values) -> str:
    """Values as one comparable string, ignoring order, case, spacing and
    punctuation ("ZBA 2026-V03" = "zba2026v03")."""
    return "|".join(sorted({re.sub(r"[^a-z0-9@.]", "", str(v).lower()) for v in values or [] if v}))


def _item_key(result: dict, item: dict) -> str:
    """One application: its document, its emails, and its case numbers, or
    its applicants when it has none."""
    return f"{doc_key(result)}#{_norm(item['emails'])}#{_norm(item.get('case_numbers')) or _norm(item.get('applicants'))}"


def _doc_key_with_emails(result: dict) -> str:
    """A pattern-rules result is one finding per document."""
    return f"{doc_key(result)}#{_norm(result['emails'])}#"


def finding_keys(result: dict) -> list[str]:
    """The keys of a result's applications that have an applicant email,
    whichever version of this script wrote it."""
    kept = with_emailed_applicants(result)
    if kept is None:
        return []
    if kept.get("ai") is not None:
        return [_item_key(kept, item) for item in kept["ai"]["items"]]
    return [_doc_key_with_emails(kept)]


def numbered_run(out_md: Path) -> tuple[Path, int, list[Path]]:
    """(where this run goes, its number, the JSON of the earlier runs). The
    first run of some dates is <dates>.md; running the same dates again
    gives <dates>_2.md, then _3, never overwriting one. A name like
    "<dates>_haiku.md" given with --out is a different series."""
    run_re = re.compile(rf"^{re.escape(out_md.stem)}(?:_(\d+))?{re.escape(out_md.suffix)}$")
    numbers = []
    if out_md.parent.is_dir():
        for p in out_md.parent.iterdir():
            m = run_re.match(p.name)
            if m and p.is_file():
                numbers.append(int(m.group(1) or 1))
    if not numbers:
        return out_md, 1, []
    earlier = []
    for n in sorted(numbers):
        md = out_md if n == 1 else out_md.with_name(f"{out_md.stem}_{n}{out_md.suffix}")
        if md.with_suffix(".json").is_file():
            earlier.append(md.with_suffix(".json"))
    n = max(numbers) + 1
    return out_md.with_name(f"{out_md.stem}_{n}{out_md.suffix}"), n, earlier


def only_new(results: list[dict], seen: set[str]) -> tuple[list[dict], int]:
    """The results cut down to the applications no earlier run reported, and
    how many were left out for having been reported already."""
    fresh: list[dict] = []
    repeated = 0
    for r in results:
        if r.get("ai") is not None:
            items = [i for i in r["ai"]["items"] if _item_key(r, i) not in seen]
            repeated += len(r["ai"]["items"]) - len(items)
            if items:
                fresh.append({**r, "ai": {**r["ai"], "items": items}})
        elif _doc_key_with_emails(r) in seen:
            repeated += 1
        else:
            fresh.append(r)
    return fresh, repeated


class ClaudeExtractor:
    """Sends each document to Claude (EXTRACT_MODEL, Haiku 5.5 by default)
    for structured items. Text goes as text; a PDF with no text layer goes
    as the PDF (its first AI_MAX_SCANNED_PAGES pages), so scanned packets
    get read too."""

    def __init__(self) -> None:
        import anthropic  # only needed when Claude is used

        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.model = (os.environ.get("EXTRACT_MODEL") or DEFAULT_MODEL).strip()
        self.effort = (os.environ.get("EXTRACT_EFFORT") or DEFAULT_EFFORT).strip().lower()
        self.name = MODEL_NAMES.get(self.model, self.model)
        self.disabled_reason: str | None = None
        self.input_tokens = 0
        self.output_tokens = 0

    def cost(self) -> float | None:
        price = MODEL_PRICES.get(self.model)
        if price is None:
            return None
        return (self.input_tokens * price[0] + self.output_tokens * price[1]) / 1_000_000

    def _create(self, blocks: list[dict]):
        output_config: dict = {"format": {"type": "json_schema", "schema": AI_SCHEMA}}
        if self.effort != "none":
            output_config["effort"] = self.effort
        params = {"model": self.model, "max_tokens": AI_MAX_TOKENS, "system": AI_SYSTEM,
                  "output_config": output_config, "messages": [{"role": "user", "content": blocks}]}
        if self.model in FALLBACK_MODELS:
            # A declined request goes on to another model in the same call,
            # chosen by the API for the kind of decline.
            return self.client.beta.messages.create(**params, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
        return self.client.messages.create(**params)

    def _blocks(self, doc: dict, files: list[dict]) -> tuple[list[dict], list[str]]:
        notes: list[str] = []
        blocks: list[dict] = []
        known = doc.get("known", {})
        context = [f"Document set: {doc['title']} ({doc['source']}, {doc['place']})"]
        if doc["source"].startswith("CEQAnet"):
            context.append("The state CEQA register lists: "
                           + "; ".join(f"{k}: {v}" for k, v in [("applicant", known.get("applicant")),
                                                               ("parcels", known.get("parcels")),
                                                               ("description", known.get("description"))] if v))
        budget = AI_MAX_CHARS
        for f in files:
            text = (f["text"] or "").strip()
            if len(text) >= 200:
                part = text[:budget]
                if len(part) < len(text):
                    notes.append(f"{f['title']}: only the first {len(part):,} of {len(text):,} characters were sent")
                budget -= len(part)
                blocks.append({"type": "text", "text": f"=== {f['title']} ===\n{part}"})
            elif f["content"] and f["content"].lstrip()[:5] == b"%PDF-":
                pdf, note = self._first_pages(f["content"])
                if pdf is None:
                    notes.append(f"{f['title']}: {note}")
                    continue
                if note:
                    notes.append(f"{f['title']}: {note}")
                blocks.append({"type": "text", "text": f"=== {f['title']} (scanned PDF follows) ==="})
                blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                               "data": base64.standard_b64encode(pdf).decode("ascii")}})
            if budget <= 0:
                break
        if not blocks and known.get("description"):
            # Every file too large or unreadable (Chino Hills' only NOP is
            # over 10 MB): the state record's own description still says
            # what the project is.
            blocks.append({"type": "text", "text": "No document could be read; the register's record above is all there is."})
            notes.append("read from the CEQAnet record only, no document")
        if blocks:
            blocks.insert(0, {"type": "text", "text": "\n".join(context)})
            blocks.append({"type": "text", "text": "List the applications in these documents."})
        return blocks, notes

    @staticmethod
    def _first_pages(content: bytes) -> tuple[bytes | None, str]:
        try:
            reader = PdfReader(io.BytesIO(content))
            pages = len(reader.pages)
            if pages <= AI_MAX_SCANNED_PAGES and len(content) <= AI_MAX_PDF_BYTES:
                return content, ""
            writer = PdfWriter()
            for page in reader.pages[:AI_MAX_SCANNED_PAGES]:
                writer.add_page(page)
            out = io.BytesIO()
            writer.write(out)
            data = out.getvalue()
            if len(data) > AI_MAX_PDF_BYTES:
                return None, "scanned PDF too large to send"
            return data, f"scanned: only the first {AI_MAX_SCANNED_PAGES} of {pages} pages were sent"
        except Exception as e:  # pypdf raises many kinds on damaged files
            return None, f"couldn't open the scanned PDF ({type(e).__name__})"

    def extract(self, doc: dict, files: list[dict]) -> tuple[dict | None, dict | None, str]:
        """(items, token usage, note). None when Claude couldn't run on it."""
        if self.disabled_reason:
            return None, None, self.disabled_reason
        blocks, notes = self._blocks(doc, files)
        if not blocks:
            return None, None, "nothing readable to send"
        a = self.anthropic
        try:
            response = self._create(blocks)
        except a.AuthenticationError:
            self.disabled_reason = "API key rejected; pattern rules used instead"
            return None, None, self.disabled_reason
        except a.PermissionDeniedError:
            self.disabled_reason = f"this API key can't use {self.model}; pattern rules used instead"
            return None, None, self.disabled_reason
        except a.NotFoundError:
            self.disabled_reason = f"no model named {self.model!r} (check EXTRACT_MODEL in .env); pattern rules used instead"
            return None, None, self.disabled_reason
        except a.BadRequestError as e:
            return None, None, f"request rejected ({e.message[:160]})"
        except a.RateLimitError:
            return None, None, "rate limited after retries"
        except a.APIStatusError as e:
            return None, None, f"API error {e.status_code}"
        except a.APIConnectionError:
            return None, None, "couldn't reach the API"
        usage = {"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens}
        self.input_tokens += usage["input_tokens"]
        self.output_tokens += usage["output_tokens"]
        if response.stop_reason == "refusal":
            return None, usage, "declined to answer"
        if response.stop_reason == "max_tokens":
            return None, usage, "answer cut off at the token limit"
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None, usage, "answer wasn't valid JSON"
        for item in data.get("items") or []:
            # Backstops for the two slips the first test runs showed.
            item["applicant_contacts"] = [c for c in item.get("applicant_contacts") or [] if not GOVERNMENT_CONTACT_RE.search(c)]
            item["case_numbers"] = [c for c in item.get("case_numbers") or [] if not re.search(r"\b(?:SCH|State\s+Clearinghouse)\b", c, re.I)]
        return data, usage, "; ".join(notes)


def make_extractor(engine: str) -> "ClaudeExtractor | None":
    """Claude when asked for and set up; otherwise None, saying why."""
    if engine == "rules":
        return None
    if not any(os.environ.get(v) for v in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE")) \
            and not (Path.home() / ".config" / "anthropic").exists():
        print("no Anthropic credentials found (put ANTHROPIC_API_KEY in .env): using the pattern rules only", flush=True)
        return None
    try:
        return ClaudeExtractor()
    except ImportError:
        print("the anthropic package isn't installed (pip install anthropic): using the pattern rules only", flush=True)
        return None


# --- output ---------------------------------------------------------------------

def _line(label: str, values) -> str:
    if not values:
        return ""
    if isinstance(values, list):
        values = "; ".join(values)
    return f"- **{label}:** {values}\n"


def _ai_markdown(ai: dict, known: dict, model: str) -> str:
    """Claude's items, one sub-list each, so every applicant keeps its own
    site, parcels, case numbers and request."""
    out = []
    head = ", ".join(x for x in [ai.get("document_kind"), ai.get("board"),
                                 " ".join(x for x in [ai.get("meeting_date"), ai.get("meeting_time")] if x)] if x)
    if head:
        out.append(f"- **Read by {MODEL_NAMES.get(model, model)}:** {head}\n")
    items = ai.get("items") or []
    if not items:
        out.append("- **No application items found in the document.**\n")
    for n, item in enumerate(items, 1):
        out.append(f"\n**{n}. {item.get('title') or 'Item'}**\n")
        for label, key in [("Applicants", "applicants"), ("Owners", "owners"), ("Email", "emails"),
                           ("Site", "site_addresses"), ("Parcels", "parcel_numbers"), ("Case numbers", "case_numbers"),
                           ("Type", "application_types"), ("Request", "request"), ("Hearing", "hearing_date")]:
            out.append(_line(label, item.get(key)))
        emails = {e.lower() for e in item.get("emails") or []}
        out.append(_line("Other contacts", [c for c in item.get("applicant_contacts") or [] if c.lower() not in emails]))
    if known.get("description"):
        out.append(f"\n- **CEQAnet description:** {known['description'][:600]}{'…' if len(known['description']) > 600 else ''}\n")
    return "".join(out)


def to_markdown(results: list[dict], heading: str, left_out: int = 0, since: str = "") -> str:
    models = sorted({r.get("ai_model") for r in results if r.get("ai") is not None})
    out = [f"# {heading}\n", f"Generated {datetime.now():%Y-%m-%d %H:%M} · {len(results)} document(s) with an applicant "
           "email" + (f"; {left_out} other(s) had none and are left out" if left_out else "") + ". "
           + (f"{since} " if since else "")
           + (f"Items were read by {', '.join(MODEL_NAMES.get(m, m) for m in models)}; confirm them against the "
              "linked PDF before acting on them.\n"
              if models else "Fields are pattern matches: confirm them against the linked PDF.\n")]
    current_date = None
    for r in results:
        if r["date"] != current_date:
            current_date = r["date"]
            try:
                pretty = date.fromisoformat(current_date).strftime("%A, %B %d, %Y")
            except (TypeError, ValueError):
                pretty = current_date or "No date"
            out.append(f"\n## {pretty}\n")
        f, k = r["fields"], r.get("known", {})
        when = f"{r['date_kind']} {r['date']}" if r["date"] else ""
        # A time only next to the hearing it belongs to.
        hearing_in_text = f.get("hearing_date_in_text")
        if f.get("hearing_time_in_text") and (r["date_kind"] in ("hearing", "meeting", "") and
                                              (not r["date"] or hearing_in_text == r["date"])):
            when += f" at {f['hearing_time_in_text']}" if when else f"hearing {hearing_in_text} at {f['hearing_time_in_text']}"
        out.append(f"\n### {r['place']} · {r['board'] or 'board not known'}\n")
        out.append(f"**{r['title']}** — {r['source']}" + (f", {when}" if when else "") + "\n\n")
        if r.get("url"):
            out.append(f"- **PDF:** [{r.get('pdf_title') or 'document'}]({r['url']})\n")
        if r.get("portal_url"):
            out.append(f"- **CEQAnet record:** {r['portal_url']}\n")
        applicant = k.get("applicant")
        out.append(_line("Applicant (CEQAnet)", applicant + (f" ({k['applicant_contact']})" if k.get("applicant_contact") else "")
                         if applicant else ""))
        out.append(_line("Applicant contact", "; ".join(x for x in [k.get("applicant_email"), k.get("applicant_phone")] if x)))
        if r.get("ai") is not None:
            out.append(_ai_markdown(r["ai"], k, r.get("ai_model", "")))
            for note in r.get("notes", []):
                out.append(f"- *{note}*\n")
            continue
        out.append(_line("Applicants named", f.get("applicants")))
        out.append(_line("Owners", f.get("owners")))
        out.append(_line("Applicant email", r.get("emails")))
        out.append(_line("Addresses", f.get("addresses")))
        known_parcels = k.get("parcels") if re.search(r"\d{3}", k.get("parcels") or "") else None  # not "See Below"
        out.append(_line("Parcels", _unique_parcels((f.get("parcels") or []) + ([known_parcels] if known_parcels else []))))
        out.append(_line("Case numbers", f.get("case_numbers")))
        out.append(_line("Request", f.get("requests")))
        out.append(_line("Phones near an applicant", f.get("phones_near_applicant")))
        if f.get("hearing_date_in_text") and f["hearing_date_in_text"] != r["date"]:
            out.append(_line("Hearing or meeting date in the text", f["hearing_date_in_text"]))
        if k.get("description"):
            out.append(f"- **Description:** {k['description'][:600]}{'…' if len(k['description']) > 600 else ''}\n")
        mentions = f.get("mentions") or ([k["applicant_mention"]] if k.get("applicant_mention") else [])
        if mentions:
            out.append("- **Where an applicant or owner is mentioned:**\n")
            for m in mentions:
                out.append(f"  > …{m}…\n")
        for note in r.get("notes", []):
            out.append(f"- *{note}*\n")
    return "".join(x for x in out if x)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", type=date.fromisoformat, help="One date (YYYY-MM-DD)")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, help="First date of a range")
    parser.add_argument("--to", dest="end", type=date.fromisoformat, help="Last date of a range (default: --from)")
    parser.add_argument("--url", help="Read just this one document")
    parser.add_argument("--source", choices=["all", "packets", "ceqa"], default="all", help="Which documents (default all)")
    parser.add_argument("--out", type=Path, help="Markdown file to write (default data/extracts/<dates>.md); JSON goes beside it")
    parser.add_argument("--engine", choices=["claude", "haiku", "rules"], default="claude",
                        help="claude (or haiku): the EXTRACT_MODEL from .env, Claude Haiku 5.5 by default, reads each "
                             "document (needs ANTHROPIC_API_KEY; falls back to rules without it); rules: pattern "
                             "matching only, no API calls")
    parser.add_argument("--refresh", action="store_true",
                        help="Read every document again, even ones already extracted and unchanged")
    args = parser.parse_args()

    if args.url:
        docs = [{"source": "url", "date": None, "date_kind": "", "board": None, "title": args.url, "url": args.url,
                 "place": args.url.split("/")[2] if "//" in args.url else args.url, "known": {}}]
        label, heading = "url", f"PDF details: {args.url}"
    else:
        start = args.date or args.start
        if start is None:
            parser.error("give --date, --from (and --to), or --url")
        end = args.date or args.end or start
        conn = get_connection()
        try:
            docs = []
            if args.source in ("all", "packets"):
                docs += packet_documents(conn, start, end)
            if args.source in ("all", "ceqa"):
                docs += ceqa_documents(conn, start, end)
        finally:
            conn.close()
        docs.sort(key=lambda d: (d["date"] or "", d["place"]))
        label = start.isoformat() if start == end else f"{start.isoformat()}_to_{end.isoformat()}"
        heading = f"PDF details for {start:%B %d, %Y}" if start == end else f"PDF details, {start:%b %d} to {end:%b %d, %Y}"

    claude = make_extractor(args.engine)
    print(f"{len(docs)} document(s) to read"
          + (f" with {claude.name} (effort {claude.effort})" if claude else " with the pattern rules")
          + (", re-reading everything" if args.refresh else ""), flush=True)
    conn = get_connection()
    store = ExtractionStore(conn, claude.model if claude else "rules", refresh=args.refresh)
    results = []
    left_out = 0
    try:
        for n, doc in enumerate(docs, 1):
            result, how = store.get(doc, claude)
            f = result["fields"]
            kept = with_emailed_applicants(result)
            if result.get("ai") is not None:
                items = result["ai"].get("items") or []
                usage = result.get("ai_usage")
                found = (f"{len(items)} item(s), {len(kept['ai']['items']) if kept else 0} with an applicant email"
                         + (f" [{usage['input_tokens']:,} in / {usage['output_tokens']:,} out tokens]" if usage else ""))
            else:
                found = (f"{len(f.get('applicants', []))} applicant(s), "
                         + (f"email {', '.join(kept['emails'])}" if kept else "no applicant email"))
            notes = [x for x in result["notes"] if not x.startswith("Extracted earlier")]
            print(f"  [{n}/{len(docs)}] {doc['place']}: {doc['title'][:60]} -> {found}"
                  + (f" ({how})" if how else "") + (f"; {'; '.join(notes)}" if notes else ""), flush=True)
            if kept:
                results.append(kept)
            else:
                left_out += 1
    finally:
        conn.close()
    c = store.counts
    print(f"{len(docs)} document(s): {c['reused'] + c['unchanged']} already extracted and reused, "
          f"{c['read']} read for the first time, {c['changed']} re-read because they changed", flush=True)
    print(f"{len(results)} with an applicant email written out; {left_out} left out for having none", flush=True)
    if claude:
        cost = claude.cost()
        print(f"{claude.name} this run: {claude.input_tokens:,} input + {claude.output_tokens:,} output tokens"
              + (f", about ${cost:.4f}" if cost is not None else " (no price on file for this model)"), flush=True)

    out_md, run, earlier = numbered_run(args.out or EXTRACTS_DIR / f"{label}.md")
    since = ""
    if earlier:
        seen: set[str] = set()
        for path in earlier:
            try:
                for r in json.loads(path.read_text(encoding="utf-8")):
                    seen.update(finding_keys(r))
            except (OSError, ValueError, TypeError, KeyError) as e:
                print(f"couldn't read the earlier run {path.name} ({e}); its findings may show again", flush=True)
        results, repeated = only_new(results, seen)
        names = ", ".join(p.with_suffix(".md").name for p in earlier)
        if not results:
            print(f"nothing new since the earlier run(s) of these dates ({names}): "
                  f"all {repeated} application(s) were reported already, so no file was written", flush=True)
            return
        print(f"run {run} of these dates: {sum(len(r['ai']['items']) if r.get('ai') else 1 for r in results)} new "
              f"application(s); {repeated} already in {names} left out", flush=True)
        heading += f" (run {run}: new since {names})"
        since = (f"Only applications that weren't in {names}; {repeated} reported there already are left out.")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(to_markdown(results, heading, left_out, since), encoding="utf-8")
    out_json = out_md.with_suffix(".json")
    out_json.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"wrote {out_md} and {out_json.name}", flush=True)


if __name__ == "__main__":
    main()

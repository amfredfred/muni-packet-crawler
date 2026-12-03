"""SQLite schema and connection helper for the municipality/meeting/packet pipeline."""

import os
import shutil
import sqlite3
import sys
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "muni.db"
DATA_DIR = DB_PATH.parent
ENV_PATH = BASE_DIR / ".env"


def load_env_file(path: Path = ENV_PATH) -> None:
    """Reads KEY=VALUE lines from the project's .env (never committed: it
    holds ANTHROPIC_API_KEY) into the environment. A variable already set
    outside wins, and an empty value is skipped, so a blank template line
    doesn't hide a key set elsewhere. Every script imports this module
    first, so they all see it, and so do the engines the dashboard starts."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value and not os.environ.get(key):
            os.environ[key] = value


load_env_file()

# A fresh deployment (e.g. a VPS clone) has no muni.db yet — only the
# committed snapshot of the static tables (see export_seed_db.py). muni.db
# itself is never committed since it also holds the live TOTP secret.
SEED_DB_PATH = DATA_DIR / "muni_seed.db"


def redirect_console_if_headless(log_filename: str) -> None:
    """Under pythonw.exe (no console attached — used so Task Scheduler can
    run this with no visible terminal window), sys.stdout/sys.stderr are
    None, not just discarded. Any bare print() would raise AttributeError
    and crash the process instantly on the very first line of output.
    Call this at the very start of main() to redirect to a log file
    instead; under a normal python.exe console, sys.stdout is a real
    stream and this is a no-op."""
    if sys.stdout is not None:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_file = open(DATA_DIR / log_filename, "a", buffering=1, encoding="utf-8")
    sys.stdout = log_file
    sys.stderr = log_file

SCHEMA = """
CREATE TABLE IF NOT EXISTS municipalities (
    id INTEGER PRIMARY KEY,
    wikidata_id TEXT UNIQUE,
    name TEXT NOT NULL,
    state TEXT NOT NULL,
    place_type TEXT NOT NULL,
    official_url TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'wikidata',
    agenda_url TEXT,
    platform TEXT,
    site_status TEXT DEFAULT 'unchecked',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_municipalities_state ON municipalities(state);
CREATE UNIQUE INDEX IF NOT EXISTS idx_municipalities_state_name ON municipalities(state, name);

CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY,
    municipality_id INTEGER NOT NULL REFERENCES municipalities(id),
    board_name TEXT,
    meeting_date TEXT,
    source_url TEXT NOT NULL,
    discovered_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(municipality_id, source_url)
);

CREATE TABLE IF NOT EXISTS packets (
    id INTEGER PRIMARY KEY,
    meeting_id INTEGER NOT NULL REFERENCES meetings(id),
    url TEXT NOT NULL,
    title TEXT,
    match_reason TEXT,
    found_via TEXT,
    discovered_at TEXT DEFAULT CURRENT_TIMESTAMP,
    reviewed INTEGER DEFAULT 0,
    UNIQUE(meeting_id, url)
);

-- Single-row table: the CHECK makes a second row impossible outright, so
-- "registered" is simply "does this one row exist" — no separate flag to
-- get out of sync. To allow a new registration, delete the row directly
-- (sqlite3 data/muni.db "DELETE FROM auth_totp") and the webapp falls back
-- to showing the setup page again on the next visit.
CREATE TABLE IF NOT EXISTS auth_totp (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    secret TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- State-directory sources that were blocked, dead, or otherwise not
-- scrapable when last checked (see README's "Checked and ruled out"
-- section for the full research). last_status lets the dashboard's retry
-- button re-test a specific URL later without re-deriving this list from
-- scratch — many of these are bot-blocks or outages that could resolve on
-- their own over time.
CREATE TABLE IF NOT EXISTS blocked_sources (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    url TEXT NOT NULL,
    reason TEXT NOT NULL,
    category TEXT NOT NULL,
    last_checked_at TEXT,
    last_status TEXT DEFAULT 'unknown',
    UNIQUE(state, url)
);

-- Packet URLs already opened in the app. prune_stale_packets moves them
-- here and deletes the packet; the crawler skips any URL listed, otherwise
-- the next pass would simply find the same link and add it back.
CREATE TABLE IF NOT EXISTS opened_links (
    url TEXT PRIMARY KEY,
    opened_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One row per municipality from the last town audit (audit_towns.py): is
-- the site alive, and does the crawler find any meeting documents of a
-- tracked board on it. final_url is where the official URL ended up after
-- redirects and http/https/www variants, which may be a new domain.
CREATE TABLE IF NOT EXISTS town_audit (
    municipality_id INTEGER PRIMARY KEY REFERENCES municipalities(id) ON DELETE CASCADE,
    verdict TEXT NOT NULL,
    detail TEXT,
    final_url TEXT,
    upcoming_docs INTEGER DEFAULT 0,
    recent_docs INTEGER DEFAULT 0,
    old_docs INTEGER DEFAULT 0,
    undated_docs INTEGER DEFAULT 0,
    sample_doc_url TEXT,
    sample_doc_title TEXT,
    checked_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- California environmental filings from CEQAnet (ingest_ceqanet.py), one
-- row per document. Every California agency files its CEQA documents with
-- this one state register, so it covers every city and county at once.
-- is_lead marks an upcoming item: a city's or county's filing that falls
-- under one of the project's keywords (keywords: Planning Commission,
-- Zoning Board, Liquor License, ...), whoever the applicant is, and whose
-- decision is still ahead — not an exemption or approval, and no decision
-- filed for its project since. hearing_date is the hearing named in its
-- description or notice, when one is; lead_reason says why a filing is or
-- isn't a lead. The rest are kept too, so the rule can change without
-- fetching again. raw_json is the full CSV row.
CREATE TABLE IF NOT EXISTS ceqa_filings (
    id INTEGER PRIMARY KEY,
    portal_url TEXT NOT NULL UNIQUE,
    sch_number TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    title TEXT,
    description TEXT,
    lead_agency TEXT,
    received TEXT,
    review_ends TEXT,
    hearing_date TEXT,
    hearing_source TEXT,
    hearing_checked INTEGER,
    cities TEXT,
    counties TEXT,
    parcels TEXT,
    actions TEXT,
    keywords TEXT,
    is_lead INTEGER NOT NULL DEFAULT 0,
    municipality_id INTEGER REFERENCES municipalities(id) ON DELETE SET NULL,
    applicant_name TEXT,
    applicant_org TEXT,
    applicant_email TEXT,
    applicant_phone TEXT,
    has_private_applicant INTEGER,
    lead_reason TEXT,
    primary_pdf_url TEXT,
    primary_pdf_title TEXT,
    primary_pdf_verified INTEGER,
    details_fetched_at TEXT,
    raw_json TEXT NOT NULL,
    ingested_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_ceqa_filings_received ON ceqa_filings(received);

-- What extract_details.py found in each document, per model ('rules' for
-- the pattern rules), so a later run reuses it instead of reading the
-- document again. doc_key is the CEQAnet record or the packet's address;
-- fingerprint is what the server said about the file (ETag, date, size)
-- and content_hash the file's bytes, either of which shows it unchanged.
-- result_json holds the fields, Claude's items and token use.
CREATE TABLE IF NOT EXISTS extractions (
    id INTEGER PRIMARY KEY,
    doc_key TEXT NOT NULL,
    model TEXT NOT NULL,
    fingerprint TEXT,
    content_hash TEXT,
    result_json TEXT NOT NULL,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    extracted_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(doc_key, model)
);

-- Every attachment listed on a filing's CEQAnet page. kind is document
-- (the environmental document itself), notice (intent/availability/hearing
-- notices), appendix, or form (transmittal and summary forms); the filing's
-- primary_pdf is the best of these, never a form.
CREATE TABLE IF NOT EXISTS ceqa_attachments (
    id INTEGER PRIMARY KEY,
    filing_id INTEGER NOT NULL REFERENCES ceqa_filings(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    title TEXT,
    group_label TEXT,
    file_type TEXT,
    size_kb INTEGER,
    kind TEXT,
    is_primary INTEGER DEFAULT 0,
    UNIQUE(filing_id, url)
);

"""

# Added after the initial schema — kept as migrations rather than folded into
# CREATE TABLE so existing databases pick them up without a manual rebuild.
MIGRATIONS = [
    ("packets", "meeting_date", "ALTER TABLE packets ADD COLUMN meeting_date TEXT"),
    ("packets", "is_upcoming", "ALTER TABLE packets ADD COLUMN is_upcoming INTEGER"),
    # Same PDF can be linked from more than one listing page for the same
    # municipality (e.g. both a "Planning Board" page and a general
    # "Agendas" page); the old UNIQUE(meeting_id, url) only deduped within
    # a single listing page, so the same packet could appear once per page
    # that referenced it. municipality_id + a real dedup index fixes that.
    ("packets", "municipality_id", "ALTER TABLE packets ADD COLUMN municipality_id INTEGER"),
    ("packets", "board_type", "ALTER TABLE packets ADD COLUMN board_type TEXT"),
    # PDF content review (set by crawl_sites.keep_applicant_packets): NULL
    # review_method means not yet reviewed. priority=1 is the actionable
    # signal — a packet whose PDF names a specific applicant/owner (e.g. a
    # liquor-license application), surfaced for follow-up ahead of routine
    # agendas. This is a best-effort text heuristic, not a verified fact.
    ("packets", "review_method", "ALTER TABLE packets ADD COLUMN review_method TEXT"),
    ("packets", "applicant_snippet", "ALTER TABLE packets ADD COLUMN applicant_snippet TEXT"),
    ("packets", "priority", "ALTER TABLE packets ADD COLUMN priority INTEGER DEFAULT 0"),
    # The text around the applicant or owner mention that got a packet kept
    # (crawl_sites.keep_applicant_packets) — why it qualified, for checking.
    ("packets", "applicant_mention", "ALTER TABLE packets ADD COLUMN applicant_mention TEXT"),
    ("ceqa_filings", "has_private_applicant", "ALTER TABLE ceqa_filings ADD COLUMN has_private_applicant INTEGER"),
    ("ceqa_filings", "lead_reason", "ALTER TABLE ceqa_filings ADD COLUMN lead_reason TEXT"),
    ("ceqa_filings", "keywords", "ALTER TABLE ceqa_filings ADD COLUMN keywords TEXT"),
    ("ceqa_filings", "hearing_date", "ALTER TABLE ceqa_filings ADD COLUMN hearing_date TEXT"),
    ("ceqa_filings", "hearing_source", "ALTER TABLE ceqa_filings ADD COLUMN hearing_source TEXT"),
    ("ceqa_filings", "hearing_checked", "ALTER TABLE ceqa_filings ADD COLUMN hearing_checked INTEGER"),
    # When a lead's CEQAnet project page was last read for a later notice
    # of exemption or determination (ingest_ceqanet.update_saved_leads).
    ("ceqa_filings", "project_checked_at", "ALTER TABLE ceqa_filings ADD COLUMN project_checked_at TEXT"),
]


def _apply_migrations(conn: sqlite3.Connection) -> None:
    # Clears tables left behind by features that were removed.
    conn.execute("DROP TABLE IF EXISTS packet_applicants")
    conn.execute("DROP TRIGGER IF EXISTS block_removed_municipalities")
    conn.execute("DROP TABLE IF EXISTS removed_municipalities")
    existing = {row[1] for row in conn.execute("PRAGMA table_info(packets)")}
    for column in ("extraction_status", "extracted_at"):
        if column in existing:
            conn.execute(f"ALTER TABLE packets DROP COLUMN {column}")

    for table, column, ddl in MIGRATIONS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(ddl)

    conn.execute(
        """
        UPDATE packets SET municipality_id = (
            SELECT municipality_id FROM meetings WHERE meetings.id = packets.meeting_id
        )
        WHERE municipality_id IS NULL
        """
    )
    # Collapse any duplicates that already exist under the old, narrower
    # dedup key before the new unique index can be created.
    conn.execute(
        """
        DELETE FROM packets WHERE id NOT IN (
            SELECT MIN(id) FROM packets GROUP BY municipality_id, url
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_packets_municipality_url ON packets(municipality_id, url)"
    )
    conn.commit()


_setup_lock = threading.Lock()
_setup_done = False


def _seed_from_snapshot_if_missing() -> None:
    if not DB_PATH.exists() and SEED_DB_PATH.exists():
        shutil.copy2(SEED_DB_PATH, DB_PATH)


def get_connection() -> sqlite3.Connection:
    """Each caller should get its own connection — sqlite3 connections
    aren't safely shared across threads. WAL mode lets concurrent readers
    coexist with a writer instead of erroring immediately, and the
    busy_timeout makes a thread wait out a brief writer conflict (e.g. two
    crawl workers finishing at the same moment) rather than raising
    'database is locked'.

    Schema creation + migrations only need to run once per process — they
    used to run on every call, which under a concurrent crawl meant every
    worker thread was re-running a full-table UPDATE and DELETE (the
    municipality_id backfill and dedup cleanup) on every single
    municipality processed. That constant redundant write traffic was the
    actual cause of 'database is locked' errors once workers were added,
    not the crawl's own (much lighter) per-municipality writes.

    The seed-from-snapshot check has to happen here too (before connect()
    creates an empty muni.db just by opening a path that doesn't exist yet)
    rather than as a separate setup script — this way every entry point
    (webapp, crawl, review, build_index) gets a pre-populated database on
    a fresh deployment automatically, with no manual step to forget."""
    global _setup_done
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not _setup_done:
        with _setup_lock:
            if not _setup_done:
                _seed_from_snapshot_if_missing()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    if not _setup_done:
        with _setup_lock:
            if not _setup_done:
                conn.executescript(SCHEMA)
                _apply_migrations(conn)
                _setup_done = True
    return conn

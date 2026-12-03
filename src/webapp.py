"""
Local control panel for the muni-packet-crawler pipeline: a dashboard to
start/stop the crawl engine, and a browser for the municipalities/meetings/
packets tables with the ability to mark packets reviewed, force a
re-crawl, or manually add/delete a municipality.

Gated by single-admin TOTP (Google Authenticator-style) — see auth.py for
the registration/login model. First visit with no admin registered shows
the setup page (QR code); every visit after that requires a 6-digit code.

Run with: python src/webapp.py, then open http://localhost:5000
"""

import html
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

# Redirect stdout/stderr (if headless — see db.redirect_console_if_headless)
# before anything riskier than the stdlib gets imported. Under pythonw.exe,
# sys.stdout/stderr start out as None; if a later import (flask, reportlab,
# playwright, ...) throws, Python's default unhandled-exception handler
# tries to print the traceback to stderr and, finding it None, fails
# silently too — the process just vanishes with no trace anywhere. Doing
# this first means any such crash lands in data/webapp.log instead.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import redirect_console_if_headless
redirect_console_if_headless("webapp.log")

from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for
from markupsafe import Markup

import auth
import invoices as invoicing
from crawl_sites import BOARD_KEYWORDS
from db import get_connection
from pdf_review import applicant_side_emails

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY_PATH = BASE_DIR / "data" / ".flask_secret_key"
PAGE_SIZE = 50

# Both background scripts this webapp can start/stop, keyed by the name
# used in URLs (/engine/<name>/start). Each gets its own subprocess slot and
# log file so the crawl and the applicant reviewer can run (or not)
# independently — starting one never touches the other's tracked state.
ENGINES = {
    "crawl": {
        "script": "crawl_sites.py",
        "log": BASE_DIR / "data" / "crawl_engine.log",
        "label": "Crawl Engine",
    },
    "extract": {
        "script": "extract_details.py",
        "log": BASE_DIR / "data" / "extract_engine.log",
        "label": "Extract PDF details",
    },
}
# Where extract_details.py writes; only these names are ever served.
EXTRACTS_DIR = BASE_DIR / "data" / "extracts"
EXTRACT_FILE_RE = re.compile(r"^[\w.\-]+\.(md|json)$")
EXTRACT_DEFAULT_DAYS = 14
# How long "loop forever" waits after one pass before starting the next, in
# seconds (crawl_sites.py --interval). A pass of every town takes about half
# an hour; agendas go up about a week ahead, so an hour's wait misses none.
CRAWL_PAUSES = {60: "1 minute", 1800: "30 minutes", 3600: "1 hour"}
DEFAULT_CRAWL_PAUSE = 1800
_engine_state: dict[str, dict] = {name: {"proc": None, "desc": ""} for name in ENGINES}


def _load_or_create_secret_key() -> bytes:
    """A hardcoded Flask secret_key would let anyone who's read this file
    forge the session cookie that marks a visitor as TOTP-authenticated —
    defeating the whole point of gating the app. Persisted here (not
    regenerated per run) so logged-in sessions survive a restart."""
    SECRET_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SECRET_KEY_PATH.exists():
        return SECRET_KEY_PATH.read_bytes()
    key = os.urandom(32)
    SECRET_KEY_PATH.write_bytes(key)
    return key


app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
app.secret_key = _load_or_create_secret_key()
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024  # logo uploads only; everything else here is small forms


@app.errorhandler(413)
def _upload_too_large(e):
    flash("That file is too large (max 8MB).")
    return redirect(url_for("invoices"))

_engine_proc: subprocess.Popen | None = None
_engine_desc: str = ""

_UNAUTHED_ENDPOINTS = {"setup", "login", "static"}


@app.before_request
def _require_auth():
    if request.endpoint in _UNAUTHED_ENDPOINTS:
        return None
    conn = get_connection()
    try:
        if not auth.is_registered(conn):
            return redirect(url_for("setup"))
    finally:
        conn.close()
    if not session.get("authenticated"):
        return redirect(url_for("login"))
    return None


@app.route("/setup", methods=["GET", "POST"])
def setup():
    conn = get_connection()
    try:
        if auth.is_registered(conn):
            # Setup already completed — the only way back here is deleting
            # the auth_totp row directly in the database.
            return redirect(url_for("login"))

        if "pending_totp_secret" not in session:
            session["pending_totp_secret"] = auth.generate_secret()
        secret = session["pending_totp_secret"]

        if request.method == "POST":
            code = request.form.get("code", "")
            if auth.verify_code(secret, code):
                if auth.register_secret(conn, secret):
                    session.pop("pending_totp_secret", None)
                    session["authenticated"] = True
                    flash("Authenticator registered. You're in.")
                    return redirect(url_for("dashboard"))
                flash("Setup already completed by another request — log in instead.")
                return redirect(url_for("login"))
            flash("That code didn't match. Check your authenticator app and try again.")

        return render_template("setup.html", qr_data_uri=auth.qr_code_data_uri(secret), secret=secret)
    finally:
        conn.close()


@app.route("/login", methods=["GET", "POST"])
def login():
    conn = get_connection()
    try:
        if not auth.is_registered(conn):
            return redirect(url_for("setup"))
        if session.get("authenticated"):
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            code = request.form.get("code", "")
            secret = auth.get_secret(conn)
            if auth.verify_code(secret, code):
                session["authenticated"] = True
                return redirect(url_for("dashboard"))
            flash("Invalid or expired code.")

        return render_template("login.html")
    finally:
        conn.close()


@app.route("/logout", methods=["POST"])
def logout():
    session.pop("authenticated", None)
    return redirect(url_for("login"))


@app.template_filter("day")
def _day(value: str | None) -> str:
    """2026-12-03 as "Thu Dec 3"; anything else as it is."""
    try:
        d = date.fromisoformat(value or "")
    except ValueError:
        return value or ""
    return f"{d:%a} {d:%b} {d.day}"


def dict_rows(cur) -> list[dict]:
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def get_all_states() -> list[str]:
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT state FROM municipalities ORDER BY state")
    states = [r[0] for r in cur.fetchall()]
    conn.close()
    return states


def is_engine_running(name: str) -> bool:
    proc = _engine_state[name]["proc"]
    return proc is not None and proc.poll() is None


# The crawl's last word on each town, in the order the coverage bar shows
# them, with the badge class each one wears.
SITE_STATUSES = [
    ("ok", "packets found", "ok"),
    ("no_packets_found", "nothing upcoming", "muted"),
    ("no_agenda_found", "no agenda page", "dim"),
    ("blocked", "blocked", "warn"),
    ("error", "error", "err"),
    ("unchecked", "not crawled yet", "idle"),
]
NEXT_MEETINGS_SHOWN = 10


@app.route("/")
def dashboard():
    conn = get_connection()
    cur = conn.cursor()
    today = date.today().isoformat()

    counts = dict(cur.execute("SELECT site_status, COUNT(*) FROM municipalities GROUP BY site_status").fetchall())
    excluded = counts.pop("excluded", 0)
    towns = sum(counts.values())
    coverage = [
        {"key": key, "label": label, "tone": tone, "n": counts.get(key, 0),
         "pct": 100 * counts.get(key, 0) / towns if towns else 0}
        for key, label, tone in SITE_STATUSES
    ]
    other = towns - sum(c["n"] for c in coverage)
    if other:
        coverage.append({"key": "other", "label": "other", "tone": "muted", "n": other, "pct": 100 * other / towns})

    up = cur.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(priority = 1), 0), COALESCE(SUM(review_method = 'scanned'), 0),
               COUNT(DISTINCT municipality_id), MIN(meeting_date), MAX(meeting_date)
        FROM packets WHERE is_upcoming = 1
        """
    ).fetchone()
    upcoming = {"n": up[0], "named": up[1], "scanned": up[2], "towns": up[3], "first": up[4], "last": up[5]}
    unknown_date = cur.execute("SELECT COUNT(*) FROM packets WHERE is_upcoming IS NULL").fetchone()[0]

    # Same window extract_details.ceqa_documents reads: a hearing still
    # ahead, or no hearing yet and comments still open.
    leads = cur.execute(
        """
        SELECT hearing_date, applicant_email FROM ceqa_filings
        WHERE is_lead = 1 AND (hearing_date >= ? OR (hearing_date IS NULL AND review_ends >= ?))
        """,
        (today, today),
    ).fetchall()
    ceqa = {
        "n": len(leads),
        "hearing": sum(1 for h, _e in leads if h),
        "emailed": sum(1 for _h, e in leads if applicant_side_emails([e or ""])),
    }

    cur.execute(
        """
        SELECT p.id, p.url, p.title, p.meeting_date, p.board_type, p.priority, p.review_method,
               p.applicant_snippet, m.id AS muni_id, m.name, m.state
        FROM packets p JOIN municipalities m ON m.id = p.municipality_id
        WHERE p.is_upcoming = 1 AND p.reviewed = 0
        ORDER BY p.meeting_date, p.priority DESC, m.name
        LIMIT ?
        """,
        (NEXT_MEETINGS_SHOWN,),
    )
    next_packets = dict_rows(cur)
    conn.close()

    engines = {}
    for name, cfg in ENGINES.items():
        log_tail = ""
        if cfg["log"].exists():
            lines = cfg["log"].read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(lines[-40:])
        proc = _engine_state[name]["proc"]
        engines[name] = {
            "label": cfg["label"],
            "running": is_engine_running(name),
            "pid": proc.pid if proc else None,
            "desc": _engine_state[name]["desc"],
            "log_tail": log_tail,
        }

    return render_template(
        "dashboard.html",
        today=today,
        towns=towns,
        excluded=excluded,
        coverage=coverage,
        upcoming=upcoming,
        unknown_date=unknown_date,
        ceqa=ceqa,
        next_packets=next_packets,
        all_states=get_all_states(),
        engines=engines,
        extract_files=list_extract_files(),
        extract_default_from=today,
        extract_default_to=(date.today() + timedelta(days=EXTRACT_DEFAULT_DAYS)).isoformat(),
        extract_model=os.environ.get("EXTRACT_MODEL") or "claude-haiku-5-5",
        extract_effort=os.environ.get("EXTRACT_EFFORT") or "low",
        extract_has_key=bool(os.environ.get("ANTHROPIC_API_KEY")),
        crawl_pauses=CRAWL_PAUSES,
        default_crawl_pause=DEFAULT_CRAWL_PAUSE,
    )


# 2026-12-02_to_2026-12-17_2.md: the dates a run covered, then its number
# when it's a re-run of the same dates (see extract_details.numbered_run).
EXTRACT_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:_to_(\d{4}-\d{2}-\d{2}))?(?:_(\d+))?(?:_(.+))?$")


def _extract_documents(json_path: Path) -> int | None:
    """How many documents a run wrote out, from its JSON twin."""
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return len(data) if isinstance(data, list) else None


def list_extract_files(limit: int = 12) -> list[dict]:
    """The newest extract files, each Markdown with its JSON twin."""
    if not EXTRACTS_DIR.is_dir():
        return []
    mds = sorted((p for p in EXTRACTS_DIR.glob("*.md") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    files = []
    for p in mds[:limit]:
        twin = p.with_suffix(".json")
        m = EXTRACT_NAME_RE.match(p.stem)
        files.append({
            "name": p.name,
            "json": twin.name if twin.is_file() else None,
            "date_from": m.group(1) if m else "",
            "date_to": (m.group(2) or m.group(1)) if m else "",
            "run": int(m.group(3)) if m and m.group(3) else 1,
            "tag": m.group(4) if m else p.stem,
            "documents": _extract_documents(twin) if twin.is_file() else None,
            "modified": datetime.fromtimestamp(p.stat().st_mtime).strftime("%b %d, %H:%M"),
            "kb": max(1, p.stat().st_size // 1024),
        })
    return files


def _extract_path(filename: str) -> Path:
    """The file in data/extracts by that name, or a 404: no other directory,
    and no name with a path in it, is ever served."""
    if not EXTRACT_FILE_RE.match(filename):
        abort(404)
    path = (EXTRACTS_DIR / filename).resolve()
    if path.parent != EXTRACTS_DIR.resolve() or not path.is_file():
        abort(404)
    return path


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC_RE = re.compile(r"(?<![*\w])\*(?!\*)(.+?)(?<!\*)\*(?![*\w])")
_BARE_URL_RE = re.compile(r"(?<![\"'>=])(https?://[^\s<]+)")


def _md_inline(text: str) -> str:
    """Escapes everything first, quotes included: the text comes from PDFs,
    so nothing in it may open a tag or break out of an href. Links are
    built from the escaped text, and only for http(s) addresses."""
    text = html.escape(text, quote=True)
    links: list[str] = []

    def keep(m: re.Match) -> str:
        links.append(f'<a href="{m.group(2)}" target="_blank" rel="noopener">{m.group(1)}</a>')
        return f"\x00{len(links) - 1}\x00"

    text = _MD_LINK_RE.sub(keep, text)
    text = _BARE_URL_RE.sub(lambda m: f'<a href="{m.group(1)}" target="_blank" rel="noopener">{m.group(1)}</a>', text)
    text = _MD_BOLD_RE.sub(r"<strong>\1</strong>", text)
    text = _MD_ITALIC_RE.sub(r"<em>\1</em>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], text)


def render_extract_markdown(md: str) -> str:
    """Just enough Markdown for the files extract_details.py writes:
    headings, bullets, quotes, bold, italics and links."""
    out: list[str] = []
    in_list = False
    for line in md.splitlines():
        stripped = line.strip()
        is_item = stripped.startswith("- ")
        if in_list and not is_item and not stripped.startswith(">"):
            out.append("</ul>")
            in_list = False
        if not stripped:
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)", stripped)
        if heading:
            level = len(heading.group(1))
            out.append(f"<h{level}>{_md_inline(heading.group(2))}</h{level}>")
        elif is_item:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_md_inline(stripped[2:])}</li>")
        elif stripped.startswith(">"):
            out.append(f'<blockquote>{_md_inline(stripped.lstrip("> "))}</blockquote>')
        else:
            out.append(f"<p>{_md_inline(stripped)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


@app.route("/extracts/<filename>")
def extract_file(filename: str):
    """A Markdown extract shown as a page; ?download=1 (or a .json) as the
    file itself."""
    path = _extract_path(filename)
    if request.args.get("download") == "1" or path.suffix == ".json":
        mimetype = "application/json" if path.suffix == ".json" else "text/markdown"
        disposition = "attachment" if request.args.get("download") == "1" else "inline"
        return Response(path.read_bytes(), content_type=f"{mimetype}; charset=utf-8",
                        headers={"Content-Disposition": f'{disposition}; filename="{path.name}"'})
    json_twin = path.with_suffix(".json")
    return render_template(
        "extract_view.html",
        name=path.name,
        json_name=json_twin.name if json_twin.is_file() else None,
        body=Markup(render_extract_markdown(path.read_text(encoding="utf-8"))),
    )


@app.route("/engine/<name>/start", methods=["POST"])
def engine_start(name: str):
    if name not in ENGINES:
        flash("Unknown engine.")
        return redirect(url_for("dashboard"))
    if is_engine_running(name):
        flash(f"{ENGINES[name]['label']} is already running.")
        return redirect(url_for("dashboard"))

    script_path = Path(__file__).resolve().parent / ENGINES[name]["script"]
    args = [sys.executable, str(script_path)]
    desc_parts = []

    if name == "crawl":
        state = request.form.get("state", "").strip()
        limit = request.form.get("limit", "").strip()
        # The dashboard sends one "mode"; the checkboxes are still read for
        # any bookmarked form that posts them.
        mode = request.form.get("mode", "")
        recheck = mode == "recheck" or request.form.get("recheck") == "1"
        forever = mode == "forever" or request.form.get("forever") == "1"
        if not state or state == "California":
            desc_parts.append("CEQAnet first")
        if state:
            args += ["--state", state]
            desc_parts.append(state)
        if limit:
            args += ["--limit", limit]
            desc_parts.append(f"limit {limit}")
        if forever:
            # Every pass goes through every town, so re-check is implied.
            pause = request.form.get("pause", type=int)
            pause = pause if pause in CRAWL_PAUSES else DEFAULT_CRAWL_PAUSE
            args += ["--forever", "--interval", str(pause)]
            desc_parts.append(f"loop forever, every town each pass, {CRAWL_PAUSES[pause]} between passes")
        elif recheck:
            args += ["--recheck"]
            desc_parts.append("recheck")
    elif name == "extract":
        try:
            start = date.fromisoformat(request.form.get("date_from", "").strip())
            end = date.fromisoformat(request.form.get("date_to", "").strip() or start.isoformat())
        except ValueError:
            flash("Pick a From date (and a To date) for the extraction.")
            return redirect(url_for("dashboard"))
        if end < start:
            flash("The To date is before the From date.")
            return redirect(url_for("dashboard"))
        source = request.form.get("source", "all")
        source = source if source in ("all", "packets", "ceqa") else "all"
        engine = "rules" if request.form.get("engine") == "rules" else "claude"
        args += ["--from", start.isoformat(), "--to", end.isoformat(), "--source", source, "--engine", engine]
        if request.form.get("refresh") == "1":
            args.append("--refresh")
            desc_parts.append("re-reading everything")
        desc_parts.append(start.isoformat() if start == end else f"{start.isoformat()} to {end.isoformat()}")
        desc_parts.append({"all": "packets + CEQA", "packets": "town packets", "ceqa": "CEQA"}[source])
        desc_parts.append("pattern rules" if engine == "rules" else os.environ.get("EXTRACT_MODEL") or "claude-haiku-5-5")

    log_path = ENGINES[name]["log"]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "w", encoding="utf-8")
    # Unbuffered, so the log shows each line as it's printed: with stdout
    # going to a file, Python otherwise holds output back in 8 KB blocks
    # and the crawl's per-town progress didn't show for hours.
    proc = subprocess.Popen(args, stdout=log_file, stderr=subprocess.STDOUT, cwd=str(BASE_DIR),
                            env={**os.environ, "PYTHONUNBUFFERED": "1"})
    desc = ", ".join(desc_parts) or "default options"
    _engine_state[name] = {"proc": proc, "desc": desc}
    flash(f"Started {ENGINES[name]['label']} ({desc}).")
    return redirect(url_for("dashboard"))


@app.route("/engine/<name>/stop", methods=["POST"])
def engine_stop(name: str):
    if name not in ENGINES:
        flash("Unknown engine.")
        return redirect(url_for("dashboard"))
    if is_engine_running(name):
        _engine_state[name]["proc"].terminate()
        flash(f"{ENGINES[name]['label']} stopped.")
    else:
        flash(f"{ENGINES[name]['label']} was not running.")
    return redirect(url_for("dashboard"))


@app.route("/municipalities")
def municipalities():
    state = request.args.get("state", "")
    status = request.args.get("status", "")
    q = request.args.get("q", "")
    page = max(1, request.args.get("page", 1, type=int))

    conn = get_connection()
    cur = conn.cursor()

    where = []
    params: list = []
    if state:
        where.append("state = ?")
        params.append(state)
    if status:
        where.append("site_status = ?")
        params.append(status)
    if q:
        where.append("name LIKE ?")
        params.append(f"%{q}%")
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    cur.execute(f"SELECT COUNT(*) FROM municipalities {where_sql}", params)
    total = cur.fetchone()[0]
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)

    cur.execute(
        f"SELECT * FROM municipalities {where_sql} ORDER BY state, name LIMIT ? OFFSET ?",
        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
    )
    rows = dict_rows(cur)
    conn.close()

    return render_template(
        "municipalities.html",
        rows=rows,
        all_states=get_all_states(),
        all_statuses=["unchecked", "ok", "no_packets_found", "no_agenda_found", "blocked", "error", "excluded"],
        state=state,
        status=status,
        q=q,
        page=page,
        total=total,
        total_pages=total_pages,
    )


@app.route("/municipalities/new", methods=["GET", "POST"])
def new_municipality():
    if request.method == "POST":
        conn = get_connection()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO municipalities (name, state, place_type, official_url, source)
            VALUES (?, ?, ?, ?, 'manual')
            ON CONFLICT(state, name) DO UPDATE SET official_url = excluded.official_url
            """,
            (request.form["name"].strip(), request.form["state"].strip(),
             request.form["place_type"], request.form["official_url"].strip()),
        )
        conn.commit()
        conn.close()
        flash(f"Added {request.form['name']}, {request.form['state']}.")
        return redirect(url_for("municipalities"))
    return render_template("new_municipality.html")


@app.route("/municipalities/<int:muni_id>")
def municipality_detail(muni_id: int):
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM municipalities WHERE id = ?", (muni_id,))
    m = dict_rows(cur)
    if not m:
        conn.close()
        flash("Municipality not found.")
        return redirect(url_for("municipalities"))
    m = m[0]

    where = ["municipality_id = ?"]
    params: list = [muni_id]
    if date_from:
        where.append("meeting_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("meeting_date <= ?")
        params.append(date_to)

    cur.execute(
        f"SELECT * FROM packets WHERE {' AND '.join(where)} ORDER BY meeting_date DESC",
        params,
    )
    packet_rows = dict_rows(cur)
    conn.close()

    return render_template(
        "municipality_detail.html", m=m, packets=packet_rows, date_from=date_from, date_to=date_to
    )


@app.route("/municipalities/<int:muni_id>/recheck", methods=["POST"])
def municipality_recheck(muni_id: int):
    conn = get_connection()
    conn.execute(
        "UPDATE municipalities SET site_status = 'unchecked', agenda_url = NULL, platform = NULL WHERE id = ?",
        (muni_id,),
    )
    conn.commit()
    conn.close()
    flash("Marked for re-check on next crawl.")
    return redirect(url_for("municipality_detail", muni_id=muni_id))


@app.route("/municipalities/<int:muni_id>/delete", methods=["POST"])
def municipality_delete(muni_id: int):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id FROM meetings WHERE municipality_id = ?", (muni_id,))
    meeting_ids = [r[0] for r in cur.fetchall()]
    for mid in meeting_ids:
        cur.execute("DELETE FROM packets WHERE meeting_id = ?", (mid,))
    cur.execute("DELETE FROM meetings WHERE municipality_id = ?", (muni_id,))
    cur.execute("DELETE FROM municipalities WHERE id = ?", (muni_id,))
    conn.commit()
    conn.close()
    flash("Deleted.")
    return redirect(url_for("municipalities"))


@app.route("/packets")
def packets():
    state = request.args.get("state", "")
    which = request.args.get("which", "upcoming")
    # Opened links stay out of the list by default; the crawl deletes them
    # for good at the end of its next pass (see prune_stale_packets).
    reviewed = request.args.get("reviewed", "0")
    board_type = request.args.get("board_type", "")
    priority_only = request.args.get("priority_only", "")
    within_days = request.args.get("within_days", "10")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    page = max(1, request.args.get("page", 1, type=int))

    where = []
    params: list = []
    if which == "upcoming":
        where.append("p.is_upcoming = 1")
        # Caps the view to a near-term window so a real but distant agenda
        # doesn't bury this week's — doesn't touch what's stored, so
        # widening/clearing this later needs no re-crawl. Only meaningful
        # for is_upcoming=1 rows (unknown-date rows have no meeting_date to
        # compare, and NULL <= X is never true in SQL, so this must not be
        # applied to the "unknown" branch — see list_upcoming.py's docstring
        # for the same gotcha).
        if within_days.strip().isdigit() and int(within_days) > 0:
            where.append("p.meeting_date <= date('now', ?)")
            params.append(f"+{int(within_days)} days")
    elif which == "unknown":
        where.append("p.is_upcoming IS NULL")
    # "all" -> no extra filter beyond the save-time exclusion of confirmed-past packets
    if state:
        where.append("m.state = ?")
        params.append(state)
    if reviewed in ("0", "1"):
        where.append("p.reviewed = ?")
        params.append(int(reviewed))
    if board_type:
        where.append("p.board_type = ?")
        params.append(board_type)
    if priority_only == "1":
        where.append("p.priority = 1")
    # Explicit date range — independent of the "which"/within_days quick
    # filters above, so e.g. "show me everything in September" is possible
    # regardless of upcoming/unknown/all. Same NULL caveat as within_days:
    # a packet with no parseable meeting_date can never match either bound,
    # so combining a date range with which=unknown always returns nothing —
    # that's correct SQL behavior, not a bug, just worth knowing.
    if date_from:
        where.append("p.meeting_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("p.meeting_date <= ?")
        params.append(date_to)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        f"""
        SELECT COUNT(*) FROM packets p
        JOIN municipalities m ON p.municipality_id = m.id
        {where_sql}
        """,
        params,
    )
    total = cur.fetchone()[0]
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)

    cur.execute(
        f"""
        SELECT p.*, m.name, m.state FROM packets p
        JOIN municipalities m ON p.municipality_id = m.id
        {where_sql}
        ORDER BY p.meeting_date IS NULL, p.meeting_date
        LIMIT ? OFFSET ?
        """,
        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE],
    )
    rows = dict_rows(cur)
    conn.close()

    return render_template(
        "packets.html",
        rows=rows,
        all_states=get_all_states(),
        all_board_types=BOARD_KEYWORDS,
        state=state,
        which=which,
        reviewed=reviewed,
        board_type=board_type,
        priority_only=priority_only,
        within_days=within_days,
        date_from=date_from,
        date_to=date_to,
        page=page,
        total=total,
        total_pages=total_pages,
    )


@app.route("/packets/<int:packet_id>/toggle_reviewed", methods=["POST"])
def toggle_reviewed(packet_id: int):
    conn = get_connection()
    conn.execute("UPDATE packets SET reviewed = 1 - reviewed WHERE id = ?", (packet_id,))
    conn.commit()
    conn.close()
    next_url = request.form.get("next") or url_for("packets")
    return redirect(next_url)


@app.route("/packets/<int:packet_id>/mark_reviewed", methods=["POST"])
def mark_reviewed(packet_id: int):
    """Fired by JS when a packet's link is clicked (see packets.html/
    municipality_detail.html) — sets reviewed=1 outright rather than
    toggling, so opening the same link twice can't accidentally flip it
    back to unreviewed. Returns JSON (not a redirect) since this is called
    via fetch(), not a form submit — the click itself still navigates
    normally to the PDF in a new tab."""
    conn = get_connection()
    conn.execute("UPDATE packets SET reviewed = 1 WHERE id = ?", (packet_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.route("/invoices/preview", methods=["POST"])
def preview_new_invoice():
    """Backs the live preview pane on the invoice page: renders the
    current (possibly invalid) form state as a real PDF — same
    generate_pdf() the download uses, so the preview can never drift from
    the actual output. Nothing here touches a database; there isn't one
    for invoices."""
    try:
        parsed = invoicing.parse_invoice_json(request.form.get("invoice_json", ""))
    except ValueError as e:
        return {"error": str(e)}, 400
    f = parsed["fields"]

    logo_image = logo_watermark = None
    logo_file = request.files.get("logo")
    if logo_file and logo_file.filename:
        try:
            logo_image, logo_watermark = invoicing.process_logo_image(logo_file.stream)
        except Exception:
            pass

    fake_invoice = {
        "invoice_number": f["invoice_number"] or "PREVIEW",
        "invoice_date": f["invoice_date"] or date.today().isoformat(),
        "due_date": f["due_date"],
        "payment_method": f["payment_method"],
        "from_name": f["from_name"],
        "from_address": f["from_address"],
        "from_phone": f["from_phone"],
        "from_email": f["from_email"],
        "to_name": f["to_name"],
        "to_address": f["to_address"],
        "to_phone": f["to_phone"],
        "to_email": f["to_email"],
        "notes": f["notes"],
        "account_details": f["account_details"],
        "theme_color": f["theme_color"],
        "logo_image": logo_image,
        "logo_watermark": logo_watermark,
    }
    pdf_bytes = invoicing.generate_pdf(fake_invoice, parsed["items"])
    return Response(pdf_bytes, mimetype="application/pdf")


@app.route("/invoices", methods=["GET", "POST"])
def invoices():
    """The whole invoice feature is one page: fill in the JSON (see the
    "How to use it" tab), preview it live, and download the PDF — nothing
    is ever saved server-side, so there's no list of past invoices and no
    edit-an-existing-invoice flow. Re-download by re-pasting the same JSON
    whenever it's needed again.

    The POST here is called via fetch() (see invoice_form.html's
    downloadPdf()), not a plain form submission — the browser's own "Save
    As" picker (File System Access API) needs the PDF bytes in hand
    before it can offer one, which a native form POST's browser-driven
    download doesn't allow. Errors come back as JSON, same shape as the
    preview endpoint, rather than a flash+redirect."""
    if request.method == "POST":
        try:
            parsed = invoicing.parse_invoice_json(request.form.get("invoice_json", ""))
        except ValueError as e:
            return {"error": str(e)}, 400
        f = parsed["fields"]
        invoice_number = f["invoice_number"] or invoicing.suggest_invoice_number()

        logo_image = logo_watermark = None
        logo_file = request.files.get("logo")
        if logo_file and logo_file.filename:
            try:
                logo_image, logo_watermark = invoicing.process_logo_image(logo_file.stream)
            except Exception:
                pass  # not a valid image — generated without it, same as the preview endpoint

        invoice = {
            "invoice_number": invoice_number,
            "invoice_date": f["invoice_date"] or date.today().isoformat(),
            "due_date": f["due_date"],
            "payment_method": f["payment_method"],
            "from_name": f["from_name"],
            "from_address": f["from_address"],
            "from_phone": f["from_phone"],
            "from_email": f["from_email"],
            "to_name": f["to_name"],
            "to_address": f["to_address"],
            "to_phone": f["to_phone"],
            "to_email": f["to_email"],
            "notes": f["notes"],
            "account_details": f["account_details"],
            "theme_color": f["theme_color"],
            "logo_image": logo_image,
            "logo_watermark": logo_watermark,
        }
        pdf_bytes = invoicing.generate_pdf(invoice, parsed["items"])
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            # A literal, fixed name rather than "{invoice_number}.pdf" — the
            # Content-Disposition filename here always wins over the PDF's
            # own /Title metadata for a real (attachment) download, so it
            # has to be set explicitly rather than relying on that.
            headers={"Content-Disposition": "attachment; filename=INVOICE.pdf"},
        )

    default_json = json.dumps(invoicing.default_invoice_json(invoicing.suggest_invoice_number()), indent=2)
    example_json = json.dumps(invoicing.EXAMPLE_INVOICE_JSON, indent=2)
    return render_template("invoice_form.html", default_json=default_json, example_json=example_json)


def main() -> None:
    app.run(debug=False, port=5000)


if __name__ == "__main__":
    main()

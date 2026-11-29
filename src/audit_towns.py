"""
Town audit: visits every municipality's site and records whether it is
worth crawling at all, so dead and unproductive towns can be removed.

Auditing deletes nothing. Each town gets one row in town_audit with a
verdict; --report summarizes them, and --remove deletes the towns with the
verdicts you name (a preview unless --yes is given).

For each town:
  1. Reachability: the official URL, then its http/https and www/no-www
     variants, each with the crawler's own retry and identified-client
     fallback. A host that resolves under neither name is dead without
     further tries. A certificate error is retried without verification,
     only to tell a lapsed certificate apart from a dead site.
  2. Discovery, for a live site: the crawler's own crawl_municipality, so
     a document counts here exactly when a crawl would find it — except
     that PDFs aren't opened for the links inside them.
  3. A verdict from what was found:
       dead       nothing answered (no DNS, no connection, timeouts), or
                  only server errors and not-found pages
       bad_cert   answers only with certificate checks off, which the
                  crawler won't do
       blocked    answers but refuses automated access (401/403/406/429)
       no_agenda  alive, but no meetings or agenda page could be found
       no_docs    meetings pages found, with no meeting documents of a
                  tracked board on them
       stale      only such documents older than STALE_AFTER_DAYS
       undated    such documents, none with a date the crawler can read
       valid      one upcoming or dated within STALE_AFTER_DAYS

Towns are audited in order of how likely they are to be dead (excluded and
error first), so the verdicts that decide removals arrive first. A run can
be stopped and resumed: towns already audited are skipped unless --fresh
or --retry names their verdict.

    python src/audit_towns.py                       # audit everything not yet audited
    python src/audit_towns.py --retry dead          # second opinion on the dead ones
    python src/audit_towns.py --report
    python src/audit_towns.py --remove dead no_agenda          # preview
    python src/audit_towns.py --remove dead no_agenda --yes    # delete
"""

import argparse
import socket
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from urllib.parse import urlparse, urlunparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import redirect_console_if_headless
redirect_console_if_headless("audit_engine.log")

import requests
import urllib3
from bs4 import XMLParsedAsHTMLWarning

import crawl_sites as cs
from db import get_connection

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # only the bad_cert check skips verification
# Some towns' "homepage" is an RSS or XML feed; the crawler reads it as HTML
# either way, and the warning would repeat once per such town in the log.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

STALE_AFTER_DAYS = 365
VERDICTS = ["dead", "bad_cert", "blocked", "no_agenda", "no_docs", "stale", "undated", "valid"]
# Ordered so the likely-dead are audited first.
STATUS_ORDER = {"excluded": 0, "error": 1, "blocked": 2, "no_agenda_found": 3, "unchecked": 4, "no_packets_found": 5, "ok": 6}


def url_variants(url: str) -> list[str]:
    """The URL as given, then with www toggled, then the same two under
    the other scheme. Plenty of these towns' records say http://www. for a
    site that now only answers at https:// without the www."""
    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = parsed.hostname or ""
    if not host:
        return [url]
    other_host = host[4:] if host.startswith("www.") else f"www.{host}"
    port = f":{parsed.port}" if parsed.port else ""
    other_scheme = "https" if parsed.scheme == "http" else "http"
    variants: list[str] = []
    for scheme in (parsed.scheme, other_scheme):
        for h in (host, other_host):
            v = urlunparse((scheme, h + port, parsed.path or "/", "", parsed.query, ""))
            if v not in variants:
                variants.append(v)
    return variants


def resolves(hostname: str, retries: int = 1) -> bool:
    for attempt in range(retries + 1):
        try:
            socket.getaddrinfo(hostname, None)
            return True
        except UnicodeError:
            return False
        except OSError:
            if attempt < retries:
                time.sleep(2)
    return False


# The first full audit ran into this machine losing DNS a fifth of the way
# through: every town after that "had no DNS record", including the 308
# that were crawling fine, and 4,800 towns were marked dead in minutes. A
# town is only called dead while these still resolve and answer.
CANARY_HOSTS = ("www.google.com", "www.wikipedia.org", "www.cloudflare.com")
OUTAGE_WAIT_SECONDS = 30
MAX_OUTAGE_WAITS = 20  # ten minutes, then the town is left for a later run


class NetworkDown(Exception):
    pass


def network_is_up() -> bool:
    for host in CANARY_HOSTS:
        if not resolves(host, retries=0):
            continue
        try:
            requests.head(f"https://{host}/", timeout=10)
            return True
        except requests.RequestException:
            continue
    return False


def wait_for_network() -> None:
    for _ in range(MAX_OUTAGE_WAITS):
        if network_is_up():
            return
        time.sleep(OUTAGE_WAIT_SECONDS)
    raise NetworkDown("no network for ten minutes")


def probe(url: str) -> tuple[requests.Response | None, str]:
    """(the homepage response if it answered 200, else None; what happened):
    'ok', an HTTP status, 'bad_cert', 'timeout' or 'no_connection'."""
    outcome = "no_connection"
    for attempt in range(2):
        refused = None
        # The crawler's own order: as this crawler first, the browser string
        # when the site refuses or hangs up. The first audit asked with the
        # browser string only and called hundreds of live towns dead.
        for headers in cs.client_order(url):
            try:
                resp = cs._get(url, headers=headers)
            except requests.exceptions.SSLError:
                try:
                    cs.wait_for_civicplus_slot(url)
                    resp = requests.get(url, headers=headers, timeout=cs.REQUEST_TIMEOUT, verify=False)
                    return None, ("bad_cert" if resp.status_code < 500 else str(resp.status_code))
                except requests.RequestException:
                    outcome = "no_connection"
                    continue
            except requests.exceptions.Timeout:
                outcome = "timeout"
                break
            except requests.RequestException:
                outcome = "no_connection"
                continue
            if resp.status_code in cs.BLOCKED_STATUSES:
                refused = str(resp.status_code)
                continue
            cs.remember_client(url, headers)
            return (resp if resp.status_code == 200 else None), ("ok" if resp.status_code == 200 else str(resp.status_code))
        if refused:
            return None, refused
        if attempt == 0:
            time.sleep(1.5)
    return None, outcome


def find_live_homepage(official_url: str) -> tuple[requests.Response | None, str, str]:
    """(homepage response or None, verdict if not alive, detail)."""
    variants = url_variants(official_url)
    hosts = {urlparse(v).hostname for v in variants}
    if not any(resolves(h) for h in hosts if h):
        return None, "dead", "no DNS record"

    outcomes: list[str] = []
    for v in variants:
        if not resolves(urlparse(v).hostname or ""):
            continue
        resp, outcome = probe(v)
        if resp is not None:
            return resp, "", ""
        outcomes.append(outcome)

    if any(o in {str(s) for s in cs.BLOCKED_STATUSES} for o in outcomes):
        return None, "blocked", "refused: " + ", ".join(sorted(set(outcomes)))
    if "bad_cert" in outcomes:
        return None, "bad_cert", "certificate fails verification"
    return None, "dead", ", ".join(sorted(set(outcomes)))


def all_documents(result: dict) -> list[dict]:
    docs: dict[str, dict] = {}
    for m in result["meetings"]:
        for p in m["direct"]:
            docs.setdefault(p["url"], p)
        for _sub, sub_direct in m["subpage_results"]:
            for p in sub_direct:
                docs.setdefault(p["url"], p)
    return list(docs.values())


def audit_town(official_url: str) -> dict:
    """Network only, no database access: runs in the worker threads.
    Raises NetworkDown rather than calling a town dead while this machine
    itself is offline; the town is then left as it was."""
    row = {"verdict": "dead", "detail": "", "final_url": None, "upcoming_docs": 0, "recent_docs": 0,
           "old_docs": 0, "undated_docs": 0, "sample_doc_url": None, "sample_doc_title": None}
    home_resp, verdict, detail = find_live_homepage(official_url)
    if verdict == "dead" and not network_is_up():
        wait_for_network()  # raises NetworkDown if it doesn't come back
        home_resp, verdict, detail = find_live_homepage(official_url)
        if verdict == "dead" and not network_is_up():
            raise NetworkDown("network dropped again")
    if home_resp is None:
        row.update(verdict=verdict, detail=detail)
        return row
    row["final_url"] = home_resp.url

    result = cs.crawl_municipality(home_resp.url, home_resp=home_resp, open_pdfs=False)
    if result["status"] == "no_agenda_found":
        row.update(verdict="no_agenda", detail="no meetings or agenda page linked")
        return row

    today = date.today()
    best: tuple[int, str, dict] | None = None  # (rank, date, doc): upcoming first, then most recent
    for doc in all_documents(result):
        if doc["meeting_date"] is None:
            row["undated_docs"] += 1
            rank, when = 1, ""
        else:
            when = doc["meeting_date"]
            age = (today - date.fromisoformat(when)).days
            if age <= 0:
                row["upcoming_docs"] += 1
                rank = 4
            elif age <= STALE_AFTER_DAYS:
                row["recent_docs"] += 1
                rank = 3
            else:
                row["old_docs"] += 1
                rank = 2
        if best is None or (rank, when) > best[:2]:
            best = (rank, when, doc)

    if best is not None:
        row["sample_doc_url"] = best[2]["url"]
        row["sample_doc_title"] = (best[2]["title"] or "")[:200]
    pages = len(result["meetings"])
    if row["upcoming_docs"] or row["recent_docs"]:
        row["verdict"] = "valid"
    elif row["undated_docs"]:
        row["verdict"] = "undated"
    elif row["old_docs"]:
        row["verdict"] = "stale"
    else:
        row["verdict"] = "no_docs"
    row["detail"] = f"{pages} meetings page(s) read" if pages else "meetings pages didn't load"
    return row


def save_audit(cur, muni_id: int, row: dict) -> None:
    cur.execute(
        """
        INSERT INTO town_audit (municipality_id, verdict, detail, final_url, upcoming_docs, recent_docs, old_docs,
                                undated_docs, sample_doc_url, sample_doc_title, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(municipality_id) DO UPDATE SET
            verdict=excluded.verdict, detail=excluded.detail, final_url=excluded.final_url,
            upcoming_docs=excluded.upcoming_docs, recent_docs=excluded.recent_docs, old_docs=excluded.old_docs,
            undated_docs=excluded.undated_docs, sample_doc_url=excluded.sample_doc_url,
            sample_doc_title=excluded.sample_doc_title, checked_at=excluded.checked_at
        """,
        (muni_id, row["verdict"], row["detail"], row["final_url"], row["upcoming_docs"], row["recent_docs"],
         row["old_docs"], row["undated_docs"], row["sample_doc_url"], row["sample_doc_title"]),
    )


def run_audit(conn, args) -> None:
    cur = conn.cursor()
    query = """
        SELECT m.id, m.name, m.state, m.official_url, m.site_status FROM municipalities m
        LEFT JOIN town_audit a ON a.municipality_id = m.id
    """
    conditions, params = [], []
    if args.retry:
        conditions.append(f"a.verdict IN ({','.join('?' * len(args.retry))})")
        params += args.retry
    elif not args.fresh:
        conditions.append("a.municipality_id IS NULL")
    if args.state:
        conditions.append("m.state = ?")
        params.append(args.state)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    rows = sorted(cur.execute(query, params).fetchall(), key=lambda r: (STATUS_ORDER.get(r[4], 9), r[0]))
    if args.limit:
        rows = rows[: args.limit]
    print(f"auditing {len(rows)} municipalities with {args.workers} workers", flush=True)

    counts: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(audit_town, url): (muni_id, name, state) for muni_id, name, state, url, _ in rows}
        for done, future in enumerate(as_completed(futures), 1):
            muni_id, name, state = futures[future]
            try:
                row = future.result()
            except NetworkDown as e:
                print(f"  {name}, {state}: {e} — left as it was", flush=True)
                continue
            except Exception as e:  # one town's surprise isn't the run's
                print(f"  {name}, {state}: unexpected error ({e}) — left as it was", flush=True)
                continue
            save_audit(cur, muni_id, row)  # main thread only — sole writer
            conn.commit()
            counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
            print(f"  [{done}/{len(rows)}] {name}, {state}: {row['verdict']} ({row['detail']})", flush=True)
    print("done —", counts, flush=True)


def report(conn) -> None:
    cur = conn.cursor()
    total = cur.execute("SELECT COUNT(*) FROM municipalities").fetchone()[0]
    audited = cur.execute("SELECT COUNT(*) FROM town_audit").fetchone()[0]
    print(f"{audited} of {total} municipalities audited\n")
    print("verdict      towns   with saved packets")
    for verdict, n, with_packets in cur.execute(
        """
        SELECT a.verdict, COUNT(*), SUM(EXISTS(SELECT 1 FROM packets p WHERE p.municipality_id = a.municipality_id))
        FROM town_audit a GROUP BY a.verdict
        """
    ).fetchall():
        print(f"  {verdict:10} {n:6}   {with_packets}")
    print("\nverdict by status before the audit")
    for status, verdict, n in cur.execute(
        """
        SELECT m.site_status, a.verdict, COUNT(*) FROM town_audit a JOIN municipalities m ON m.id = a.municipality_id
        GROUP BY 1, 2 ORDER BY 1, 2
        """
    ).fetchall():
        print(f"  {status:17} {verdict:10} {n}")

    moved = [
        (name, state, official, final)
        for name, state, official, final in cur.execute(
            """
            SELECT m.name, m.state, m.official_url, a.final_url FROM town_audit a
            JOIN municipalities m ON m.id = a.municipality_id WHERE a.final_url IS NOT NULL
            """
        )
        if cs.site_domain(urlparse(official).hostname or "") != cs.site_domain(urlparse(final).hostname or "")
    ]
    print(f"\n{len(moved)} live town(s) whose site now answers on a different domain, e.g.:")
    for name, state, official, final in moved[:10]:
        print(f"  {name}, {state}: {official} -> {final}")


def remove(conn, verdicts: list[str], yes: bool) -> None:
    """Deletes towns with these verdicts, with their packets and meeting
    rows. Without yes, only says what would go."""
    cur = conn.cursor()
    marks = ",".join("?" * len(verdicts))
    ids = [r[0] for r in cur.execute(f"SELECT municipality_id FROM town_audit WHERE verdict IN ({marks})", verdicts)]
    packets = cur.execute(
        f"SELECT COUNT(*) FROM packets WHERE municipality_id IN (SELECT municipality_id FROM town_audit WHERE verdict IN ({marks}))",
        verdicts,
    ).fetchone()[0]
    print(f"{len(ids)} municipalities with verdict {', '.join(verdicts)}, holding {packets} saved packet(s)")
    if not yes:
        print("preview only — nothing deleted. Add --yes to delete them.")
        return
    cur.execute("CREATE TEMP TABLE doomed (id INTEGER PRIMARY KEY)")
    cur.executemany("INSERT INTO doomed (id) VALUES (?)", [(i,) for i in ids])
    cur.execute("DELETE FROM packets WHERE municipality_id IN (SELECT id FROM doomed)")
    cur.execute("DELETE FROM packets WHERE meeting_id IN (SELECT id FROM meetings WHERE municipality_id IN (SELECT id FROM doomed))")
    cur.execute("DELETE FROM meetings WHERE municipality_id IN (SELECT id FROM doomed)")
    cur.execute("DELETE FROM town_audit WHERE municipality_id IN (SELECT id FROM doomed)")
    cur.execute("DELETE FROM municipalities WHERE id IN (SELECT id FROM doomed)")
    deleted = cur.rowcount
    conn.commit()
    print(f"deleted {deleted} municipalities")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", help="Only audit municipalities in this state")
    parser.add_argument("--limit", type=int, help="Audit at most this many")
    # 32 at once was the first run's setting when DNS gave out on this machine.
    parser.add_argument("--workers", type=int, default=12, help="Concurrent worker threads (default 12)")
    parser.add_argument("--fresh", action="store_true", help="Re-audit towns that already have a verdict")
    parser.add_argument("--retry", nargs="+", choices=VERDICTS, metavar="VERDICT", help="Re-audit only towns with these verdicts")
    parser.add_argument("--report", action="store_true", help="Summarize the audit; no network")
    parser.add_argument("--remove", nargs="+", choices=VERDICTS, metavar="VERDICT", help="Delete towns with these verdicts")
    parser.add_argument("--yes", action="store_true", help="With --remove: actually delete")
    args = parser.parse_args()

    conn = get_connection()
    try:
        if args.report:
            report(conn)
        elif args.remove:
            remove(conn, args.remove, args.yes)
        else:
            run_audit(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    main()

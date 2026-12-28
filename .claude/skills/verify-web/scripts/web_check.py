#!/usr/bin/env python3
"""Drive the LedgerLens web page (add and delete companies) in a real browser, as a user would.

    .venv/bin/python .claude/skills/verify-web/scripts/web_check.py [--run ID] <command> ...

Commands: start, doctor, journey NAME|all, control, stop. Journeys: refusals, add, delete, inactive,
foreign, security, layout, failures, limit. Run `ll_verify.py launch --skill verify-web` first.
It builds on the shared helper (verify-ledgerlens/scripts/ll_verify.py): run state, evidence, the
throwaway database and scratch folder. The page it drives is an isolated copy (its own port, never
8082) that points at the run's database and scratch RAW_DIR. The user's real page on 8082 is only
asked "do you answer?" and never driven. It never prints the environment or the database URL.
"""

import argparse
import contextlib
import hashlib
import http.server
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import urlsplit

sys.dont_write_bytecode = True  # a .pyc would carry the absolute path of this checkout
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "verify-ledgerlens/scripts"))
import httpx  # noqa: E402
import ll_verify as ll  # noqa: E402
import psycopg  # noqa: E402
from ledgerlens.db import connect  # noqa: E402
from ledgerlens.edgar.client import EdgarClient  # noqa: E402
from ledgerlens.edgar.finder import get_json  # noqa: E402
from ledgerlens.watchlist import delete_company  # noqa: E402
from playwright.sync_api import Error as PWError  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

REAL_PORT = 8082  # the user's own page: asked if it answers, never driven
HELPER = Path(ll.__file__)
PAGE_FILE = ll.ROOT / "src/ledgerlens/web.html"
LOCK = ll.ROOT / "data/.update.lock"  # the one LedgerLens.command and the page take
LOGS = ll.ROOT / "data/logs"
EXCHANGES_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
UPDATE_WAIT = 900  # seconds an update may take
SEC_BLOCK = re.compile(r"blocked by SEC|limiting requests|HTTP (403|429)|status of (403|429)")
FILLERS = ("AAPL MSFT AMZN GOOGL META NVDA TSLA JPM V WMT XOM PG MA HD CVX KO PEP COST MRK AVGO "
           "LLY BAC ORCL ABBV").split()
EXPECT_MS = 15_000

expect.set_options(timeout=EXPECT_MS)

RESULTS: list[bool] = []
LINES: list[str] = []  # the checks of the journey that is running


class SecStop(Exception):
    """The SEC is blocking this client: stop everything that needs it."""


def check(ok: bool, what: str, detail: str = "") -> bool:
    line = f"{'PASS' if ok else 'FAIL'}  {what}" + (f"  [{detail}]" if detail else "")
    RESULTS.append(bool(ok))
    LINES.append(line)
    print(line, flush=True)
    return bool(ok)


def want(what: str, fn, detail: str = "") -> bool:
    """A check made of a browser expectation: PASS when it holds within the wait."""
    try:
        fn()
    except (PWError, AssertionError) as e:
        return check(False, what, " ".join(ll.redact(str(e)).split())[:240])
    return check(True, what, detail)


def info(text: str) -> None:
    LINES.append("INFO  " + text)
    print("INFO  " + text, flush=True)


def until(fn, timeout: float = 30, every: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(every)
    return None


# ---------------------------------------------------------------- processes and the page's state file

def web_file(state: dict) -> Path:
    return ll.SCRATCH / state["run"] / "web.json"


def load_web(state: dict) -> dict:
    if not web_file(state).exists():
        ll.die("no page started for this run: run `start` first")
    return json.loads(web_file(state).read_text())


def save_web(state: dict, w: dict) -> None:
    web_file(state).write_text(json.dumps(w, indent=1))


def command_of(pid: int) -> str:
    return subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True,
                          text=True).stdout.strip()


def ours(pid: int, port: int) -> bool:
    """The process is a page this script started (its command line carries its own port)."""
    return f"web.PORT={port};" in command_of(pid)


def listener_pid(port: int) -> int | None:
    out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                         capture_output=True, text=True).stdout.split()
    return int(out[0]) if out else None


def listen_addresses(pid: int) -> list[str]:
    out = subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
                         capture_output=True, text=True).stdout
    return sorted({line[1:] for line in out.splitlines() if line.startswith("n")})


def started_at(pid: int) -> str:
    env = os.environ | {"LC_ALL": "C", "TZ": "UTC"}  # as LedgerLens.command and web.py
    return subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                          text=True, env=env).stdout.strip()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def spawn(state: dict, w: dict, log: str, env: dict | None = None) -> tuple[subprocess.Popen, int]:
    """Start an isolated page on a free port. It and its port are recorded at once, so `stop` can
    find it even if this script dies."""
    port = free_port()
    assert port != REAL_PORT
    code = f"from ledgerlens import web; web.PORT={port}; web.serve()"
    out = (ll.SCRATCH / state["run"] / log).open("ab")
    p = subprocess.Popen([str(ll.PY), "-c", code], cwd=ll.ROOT, env=env or ll.env_for(state),
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
    w.setdefault("extra", []).append({"pid": p.pid, "port": port, "log": log})
    save_web(state, w)
    return p, port


def gone(pid: int) -> bool:
    """The process has ended (a child of this script is reaped first, or it would stay a zombie)."""
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    return not command_of(pid)


def wait_ready(p: subprocess.Popen, port: int, seconds: float = 40) -> bool:
    def answers():
        if p.poll() is not None:
            return None
        try:
            return httpx.get(f"http://127.0.0.1:{port}/", timeout=3).status_code == 200
        except httpx.HTTPError:
            return False

    return bool(until(answers, seconds, 0.5))


def stop_page(pid: int, port: int) -> str:
    """Stop one page process after checking by `ps` that it is ours. Never by name."""
    if not command_of(pid):
        return "already gone"
    if not ours(pid, port):
        return f"pid {pid} is not our page: left alone"
    os.kill(pid, signal.SIGTERM)
    if not until(lambda: gone(pid), 10, 0.2):
        if ours(pid, port):
            os.kill(pid, signal.SIGKILL)
        until(lambda: gone(pid), 5, 0.2)
    return "stopped" if gone(pid) else "STILL RUNNING"


def url_of(w: dict, path: str = "/") -> str:
    return f"http://127.0.0.1:{w['port']}{path}"


def api(w: dict, method: str, path: str, **kw) -> httpx.Response:
    with httpx.Client(timeout=120) as c:
        return c.request(method, url_of(w, path), **kw)


def real_page() -> tuple[bool, int | None]:
    """Does the user's own page answer? (Only a GET of its first page.)"""
    try:
        r = httpx.get(f"http://127.0.0.1:{REAL_PORT}/", timeout=3)
        return r.status_code == 200 and "LedgerLens" in r.text, listener_pid(REAL_PORT)
    except httpx.HTTPError:
        return False, listener_pid(REAL_PORT)


def lock_held() -> str | None:
    """None when no update holds data/.update.lock, else who (a live process) or 'stale'."""
    if not LOCK.is_symlink():
        return "unreadable lock" if LOCK.exists() else None
    pid, _, started = os.readlink(LOCK).partition("|")
    return f"pid {pid}" if pid.isdigit() and started and started_at(int(pid)) == started else None


# ---------------------------------------------------------------- the run database, read only

def q(state: dict, sql: str, params=()):
    return ll.query(state, sql, params)[1]


def one(state: dict, sql: str, params=()):
    return q(state, sql, params)[0][0]


COMPANIES_SQL = (
    "SELECT e.id, w.active, (SELECT min(value) FROM entity_identifiers i WHERE i.entity_id = e.id "
    "AND i.scheme = 'ticker') AS ticker, e.name, count(d.id) AS documents, "
    "count(d.id) FILTER (WHERE d.status IN ('queued', 'downloaded') OR (d.status = 'parsed' AND "
    "d.indexed_at IS NULL)) AS loading, to_char(max(d.published_at), 'YYYY-MM-DD') AS newest "
    "FROM watchlist w JOIN entities e ON e.id = w.entity_id LEFT JOIN documents d ON "
    "d.entity_id = e.id GROUP BY e.id, w.active ORDER BY w.active DESC, e.name")


def table_names(state: dict) -> list[str]:
    return [r[0] for r in q(state, "SELECT table_name FROM information_schema.tables WHERE "
                                   "table_schema = 'public' AND table_type = 'BASE TABLE' AND "
                                   "table_name <> 'schema_migrations' ORDER BY 1")]


def totals(state: dict) -> dict[str, int]:
    return {t: one(state, f"SELECT count(*) FROM {t}") for t in table_names(state)}


def db_size(state: dict) -> int:
    return one(state, "SELECT pg_database_size(current_database())")


def company(state: dict, ticker: str):
    """(entity id, name) of the entity holding the ticker, or None."""
    rows = q(state, "SELECT e.id, e.name FROM entities e JOIN entity_identifiers i ON i.entity_id "
                    "= e.id AND i.scheme = 'ticker' WHERE i.value = %s", (ticker,))
    return rows[0] if rows else None


def active_count(state: dict) -> int:
    return one(state, "SELECT count(*) FROM watchlist WHERE active")


def stats(state: dict, eid: int) -> dict:
    """What is stored for one company: documents by state, and what was made from them."""
    row = q(state, "SELECT count(*), count(*) FILTER (WHERE status = 'parsed' AND indexed_at IS NOT "
                   "NULL), count(*) FILTER (WHERE status = 'failed'), to_char(max(published_at), "
                   "'YYYY-MM-DD'), (SELECT count(*) FROM blocks b JOIN documents x ON x.id = "
                   "b.document_id WHERE x.entity_id = %(e)s), (SELECT count(*) FROM passages p JOIN "
                   "blocks b ON b.id = p.block_id JOIN documents x ON x.id = b.document_id WHERE "
                   "x.entity_id = %(e)s), (SELECT count(*) FROM figures WHERE entity_id = %(e)s), "
                   "(SELECT count(*) FROM insider_trades WHERE entity_id = %(e)s) FROM documents "
                   "WHERE entity_id = %(e)s", {"e": eid})[0]
    keys = ("documents", "loaded", "failed", "newest", "blocks", "passages", "figures", "trades")
    return dict(zip(keys, row, strict=True))


def view(state: dict) -> str:
    """The run database as a person would look at it: rows per table and the companies."""
    counts = totals(state)
    cols, rows = ll.query(state, COMPANIES_SQL)
    return ("rows per table: " + ", ".join(f"{t}={n}" for t, n in counts.items())
            + f"\nraw files: {len(raw_listing(state))}\ncompanies:\n" + ll.table(cols, rows))


def raw_listing(state: dict) -> set[str]:
    raw = Path(state["raw_dir"])
    return {p.relative_to(raw).as_posix() for p in raw.rglob("*") if p.is_file()}


def holds(state: dict, eid: int, docs: list, blocks: list) -> dict[str, int]:
    """Rows of every table that belong to one company (by entity, document or block id)."""
    cols = {}
    for t, c in q(state, "SELECT table_name, column_name FROM information_schema.columns WHERE "
                         "table_schema = 'public' AND column_name IN ('entity_id', 'document_id', "
                         "'block_id')"):
        cols.setdefault(t, set()).add(c)
    found = {}
    for t in table_names(state):
        parts = ["id = %(e)s"] if t == "entities" else []
        parts += [f"{c} = {'%(e)s' if c == 'entity_id' else 'ANY(%(' + c[0] + ')s::bigint[])'}"
                  for c in ("entity_id", "document_id", "block_id") if c in cols.get(t, ())]
        found[t] = one(state, f"SELECT count(*) FROM {t} WHERE " + " OR ".join(parts),
                       {"e": eid, "d": docs, "b": blocks}) if parts else 0
    return found


def snapshot_company(state: dict, eid: int) -> dict:
    docs = [r[0] for r in q(state, "SELECT id FROM documents WHERE entity_id = %s ORDER BY id", (eid,))]
    blocks = [r[0] for r in q(state, "SELECT b.id FROM blocks b JOIN documents d ON d.id = "
                                     "b.document_id WHERE d.entity_id = %s ORDER BY b.id", (eid,))]
    files = dict(q(state, "SELECT DISTINCT storage_path, sha256 FROM documents WHERE entity_id = %s "
                          "AND storage_path IS NOT NULL", (eid,)))
    return {"eid": eid, "name": one(state, "SELECT name FROM entities WHERE id = %s", (eid,)),
            "docs": docs, "blocks": blocks, "files": files,
            "held": holds(state, eid, docs, blocks)}


def sha_ok(raw: Path, path: str, sha: str) -> bool:
    f = raw / path
    return f.is_file() and hashlib.sha256(f.read_bytes()).hexdigest() == sha


def delete_findings(state: dict, v: dict, o: dict, totals0: dict, raw0: set) -> dict:
    """What must be true after company `v` was deleted (`o` is another company that must be
    untouched): name -> (ok, detail). Used by the delete journey and, on wrong states, by `control`."""
    raw = Path(state["raw_dir"])
    left = holds(state, v["eid"], v["docs"], v["blocks"])
    now = totals(state)
    o_now = holds(state, o["eid"], o["docs"], o["blocks"])
    gone = [p for p in v["files"] if not (raw / p).exists()]
    lost = {t: now[t] - (totals0[t] - v["held"][t]) for t in now if now[t] != totals0[t] - v["held"][t]}
    kept = [p for p, sha in o["files"].items() if sha_ok(raw, p, sha)]
    after = raw_listing(state)
    return {
        "no row of the deleted company is left in any table": (
            not any(left.values()), f"rows left: { {t: n for t, n in left.items() if n} or 'none'}"),
        "its original files are gone from RAW_DIR": (
            len(gone) == len(v["files"]), f"{len(gone)} of {len(v['files'])} gone"),
        "every table lost exactly the deleted company's rows": (
            not lost, f"tables that differ: {lost or 'none'}"),
        "the other company's rows are unchanged in every table": (
            o_now == o["held"], f"{sum(o_now.values())} rows now, {sum(o['held'].values())} before"),
        "the other company's originals are still there with the right hashes": (
            len(kept) == len(o["files"]), f"{len(kept)} of {len(o['files'])}"),
        "RAW_DIR lost only the deleted company's originals": (
            after == raw0 - set(v["files"]), f"{len(raw0)} files before, {len(after)} after, "
            f"{len(v['files'])} expected gone"),
    }


def report(findings: dict) -> None:
    for what, (ok, detail) in findings.items():
        check(ok, what, detail)


def check_raw(state: dict, journey: str, step: str) -> None:
    """The helper's check-raw: every original is on disk under its sha256, no stray file."""
    code, out = run_ll(state, "check-raw", "--feature", f"web/{journey}", "--step", step)
    check(code == 0, "originals on disk match the database (ll check-raw)",
          next((x for x in out.splitlines() if "documents with an original" in x), ""))


def run_ll(state: dict, *args: str) -> tuple[int, str]:
    r = subprocess.run([str(ll.PY), str(HELPER), "--run", state["run"], *args], cwd=ll.ROOT,
                       capture_output=True, text=True)
    return r.returncode, ll.redact(r.stdout + r.stderr)


# ---------------------------------------------------------------- the browser

class Watch:
    """What the page did: errors in the console, uncaught errors, and the API requests it sent."""

    def __init__(self, page):
        self.errors: list[str] = []
        self.sent: list[tuple[str, str]] = []
        self.answers: list[tuple[str, str, int]] = []
        self.checked = 0
        page.on("console", lambda m: self.errors.append(m.text[:300]) if m.type == "error" else None)
        page.on("pageerror", lambda e: self.errors.append("pageerror: " + str(e)[:300]))
        page.on("request", lambda r: self.sent.append((r.method, urlsplit(r.url).path))
                if "/api/" in r.url else None)
        page.on("response", lambda r: self.answers.append((r.request.method, urlsplit(r.url).path,
                r.status)) if "/api/" in r.url else None)

    def no_errors(self, what: str, allow=()) -> None:
        """Every console or page error since the last call must be one of `allow` (substrings)."""
        new, self.checked = self.errors[self.checked:], len(self.errors)
        bad = [e for e in new if not any(a in e for a in allow)]
        check(not bad, f"no unexpected console or page errors: {what}",
              "; ".join(bad)[:300] if bad else (f"{len(new)} expected" if new else ""))


@contextlib.contextmanager
def browser(state: dict, journey: str, width: int = 1280, scheme: str = "light"):
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        ctx.set_default_timeout(EXPECT_MS)
        page = ctx.new_page()
        watch = Watch(page)
        try:
            yield page, watch
        except BaseException:
            with contextlib.suppress(Exception):
                evid(state, journey, "stopped-here", page)
            raise
        finally:
            ctx.close()
            b.close()


def evid(state: dict, journey: str, step: str, page, extra: str = "") -> None:
    """Evidence of one moment: the page's ARIA snapshot (with the database views in `extra`) and a
    screenshot, side by side with the same number."""
    aria = page.locator("body").aria_snapshot()
    path = ll.write_evidence(state, f"web/{journey}", step,
                             f"url: {ll.redact(page.url)}\n--- page (ARIA) ---\n{aria}\n"
                             + (f"--- database and files ---\n{extra}\n" if extra else ""))
    page.screenshot(path=str(path.with_suffix(".png")), full_page=True)


def ticker_box(page):
    return page.get_by_label("Ticker symbol")


def add_button(page):
    return page.get_by_role("button", name="Add company")


def message(page):
    return page.get_by_role("status")


def row_of(page, ticker: str):
    return page.get_by_role("row").filter(has=page.get_by_role("cell", name=ticker, exact=True))


def delete_button(page, name: str):
    return page.get_by_role("button", name=f"Delete {name}", exact=True)


def title(page, text: str):
    return page.get_by_role("heading", name=text, exact=True)


def submit(page, ticker: str, exchange: str) -> None:
    ticker_box(page).fill(ticker)
    page.get_by_label("Stock exchange").select_option(exchange)
    add_button(page).click()


def status(w: dict) -> dict:
    return api(w, "GET", "/api/status").json()


def wait_update(w: dict, appear: float = 60, timeout: float = UPDATE_WAIT) -> tuple[dict, bool]:
    """Wait for the update just started to run and end. Returns (status, whether it was seen
    running). Stops everything if the SEC is blocking."""
    seen = bool(until(lambda: status(w)["update"]["running"], appear, 0.5))
    s = until(lambda: (lambda x: x if not x["update"]["running"] else None)(status(w)), timeout, 1)
    s = s or status(w)
    if SEC_BLOCK.search("\n".join(s["update"]["lines"])):
        raise SecStop("the update's output says the SEC is blocking")
    return s, seen


def settle(w: dict) -> None:
    """The page must be idle before a journey ends: nothing may keep running."""
    wait_update(w, appear=0)


def sec_exchange(ticker: str) -> list[str]:
    with EdgarClient() as client:
        data = get_json(client, EXCHANGES_URL)
    return sorted({r[3] or "no exchange" for r in data["data"] if r[2] == ticker})


def precondition(ok: bool, what: str, detail: str = "") -> bool:
    return check(ok, "precondition: " + what, detail)


def add_loaded(state: dict, w: dict, page, watch, ticker: str, exchange: str) -> int | None:
    """Add a company through the page, wait for its update to end, return its entity id."""
    submit(page, ticker, exchange)
    want(f"{ticker}: the page says it was added",
         lambda: expect(message(page)).to_have_text(re.compile(r"^Added .+\.$")))
    s, seen = wait_update(w)
    check(seen and s["update"]["exit_code"] == 0, f"{ticker}: the update ran and ended with code 0",
          f"code {s['update']['exit_code']}, seen running: {seen}")
    found = company(state, ticker)
    return found[0] if found else None


# ---------------------------------------------------------------- guards and doctor

def guards(state: dict, w: dict, browser_check: bool = False) -> bool:
    """The conditions every journey needs. A FAIL means do not drive."""
    start = len(RESULTS)
    pid, port = w["pid"], w["port"]
    alive = bool(command_of(pid))
    check(alive and ours(pid, port) and listener_pid(port) == pid and port != REAL_PORT,
          "our page process is alive and owns its port", f"pid {pid}, port {port}")
    env = subprocess.run(["ps", "-E", "-ww", "-p", str(pid), "-o", "command="], capture_output=True,
                         text=True).stdout
    check(re.search(rf"DATABASE_URL=.*?dbname={state['db']}(\s|$)", env) is not None
          and f"RAW_DIR={state['raw_dir']}" in env,
          "the page runs on the run's database and scratch RAW_DIR (read from its environment)")
    try:
        served = httpx.get(url_of(w), timeout=10).text
        check(served == PAGE_FILE.read_text(), "the page served is src/ledgerlens/web.html on disk",
              f"{len(served)} characters, page sha256 {hashlib.sha256(served.encode()).hexdigest()}")
        shown = httpx.get(url_of(w, "/api/status"), timeout=30)
        names = {(c["id"], c["name"], c["documents"]) for c in shown.json()["companies"]}
        mine = {(r[0], r[3], r[4]) for r in q(state, COMPANIES_SQL)}
        with psycopg.connect(ll.real_url()) as conn:  # read only
            conn.read_only = True
            real = {r[0] for r in conn.execute("SELECT e.name FROM watchlist w JOIN entities e ON "
                                               "e.id = w.entity_id")}
        check(shown.status_code == 200 and names == mine
              and not (real and {n[1] for n in names} == real),
              "the companies on the page are the run database's, not the real one's",
              f"{len(names)} on the page, {len(real)} companies in the real database")
        running = shown.json()["update"]["running"]
    except (httpx.HTTPError, psycopg.Error, ValueError) as e:
        check(False, "the page answers and shows the run database", type(e).__name__)
        running = False
    answers, real_pid = real_page()
    check(answers and real_pid == w.get("real_pid"),
          f"the user's real page on {REAL_PORT} answers, same process as at start",
          f"pid {real_pid}, at start {w.get('real_pid')}")
    held = lock_held()
    check(held is None, "no live update lock (data/.update.lock)", held or "")
    check(not running, "no update is running in the page")
    if browser_check:
        try:
            with sync_playwright() as p:
                b = p.chromium.launch()
                version = b.version
                b.close()
            check(True, "playwright and chromium launch", f"chromium {version}")
        except PWError as e:
            check(False, "playwright and chromium launch", str(e).splitlines()[0][:200])
    return all(RESULTS[start:])


def cmd_start(a):
    state = ll.load(a.run)
    if web_file(state).exists():
        ll.die("a page was already started for this run: `stop` it first")
    answers, real_pid = real_page()
    if not answers:  # LedgerLens.command would start the user's page with the throwaway database
        ll.die(f"the real page on {REAL_PORT} does not answer: refusing to start. A page driven "
               "by LedgerLens.command would be started on that port pointing at the throwaway "
               "database", 1)
    # Every update rotates data/logs (the 20 latest are kept): keep the user's logs to put back.
    backup = ll.SCRATCH / state["run"] / "logs-backup"
    backup.mkdir()
    for f in LOGS.glob("ledgerlens-*.log"):
        shutil.copy2(f, backup / f.name)
    w = {"real_pid": real_pid}
    p, port = spawn(state, w, "web-server.log")
    w |= {"pid": p.pid, "port": port}
    w["extra"] = []
    save_web(state, w)

    def ready():
        if p.poll() is not None:
            ll.die("the page exited at start: " + ll.redact((ll.SCRATCH / state["run"] /
                   "web-server.log").read_text())[-400:], 1)
        try:
            return httpx.get(url_of(w, "/api/status"), timeout=5).status_code == 200
        except httpx.HTTPError:
            return False

    if not until(ready, 60, 0.5):
        stop_page(p.pid, port)
        ll.die("the page did not answer /api/status within 60 s", 1)
    n = len(httpx.get(url_of(w, "/api/status")).json()["companies"])
    out = (f"started our page: pid {p.pid}, port {port} (not {REAL_PORT}), on the run's database "
           f"and scratch RAW_DIR; {n} companies\nthe user's real page: pid {real_pid}, answering")
    print(out)
    ll.write_evidence(state, "web", "start", out + "\n")


def cmd_doctor(a):
    state = ll.load(a.run)
    w = load_web(state)
    ok = guards(state, w, browser_check=True)
    info("state: " + view(state).splitlines()[0])
    ll.write_evidence(state, "web", "doctor", "\n".join(LINES) + "\n")
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------- journeys

def j_refusals(state, w):
    """Nothing wrong may be stored or started: empty, unknown, wrong exchange, unsupported."""
    if not precondition(len(q(state, COMPANIES_SQL)) == 0, "the run database has no company yet"):
        return
    before = status(w)["update"]
    with browser(state, "refusals") as (page, watch):
        page.goto(url_of(w))
        want("the page shows its title", lambda: expect(page).to_have_title("LedgerLens"))
        want("the stock exchange list has an LSE option that is disabled",
             lambda: expect(page.get_by_role("option", name="LSE (not available yet)")).to_be_disabled())
        want("no company listed on a new page", lambda: expect(page.get_by_role("cell")).to_have_count(0))
        evid(state, "refusals", "start", page, view(state))

        sent = len(watch.sent)
        add_button(page).click()
        invalid = ticker_box(page).evaluate("e => [e.validity.valueMissing, e.validationMessage]")
        check(invalid[0] is True, "empty ticker: the browser's own validation stops the form",
              f"message {invalid[1]!r}")
        page.wait_for_timeout(500)  # a request, if one were sent, goes out at once
        check(len(watch.sent) == sent, "empty ticker: no request was sent")
        check(message(page).inner_text() == "", "empty ticker: no message shown by the page")
        evid(state, "refusals", "empty-ticker", page)

        for step, ticker, exchange, said in (
                ("blank-ticker", "   ", "NYSE", "Write a ticker symbol"),
                ("unknown-ticker", "ZZZZNOPE", "NYSE", "No SEC company has ticker ZZZZNOPE"),
                ("wrong-exchange", "ANT", "NYSE", "SEC lists ANT on Nasdaq, not on NYSE")):
            submit(page, ticker, exchange)
            want(f"{step}: the page says {said!r}", lambda: expect(message(page)).to_have_text(said))
            want(f"{step}: Add is usable again", lambda: expect(add_button(page)).to_be_enabled())
            evid(state, "refusals", step, page)
        watch.no_errors("refusal steps", allow=("status of 400",))
        want("no company is listed after the refusals",
             lambda: expect(page.get_by_role("cell")).to_have_count(0))

    lse = api(w, "POST", "/api/companies", json={"ticker": "SHEL", "exchange": "LSE"})
    check(lse.status_code == 400 and "not supported yet" in lse.json()["error"],
          "LSE sent straight to the API is refused", f"{lse.status_code} {lse.json()}")
    after = status(w)["update"]
    check(after == before and after["exit_code"] is None and not after["running"],
          "no update ran or started", f"exit code {after['exit_code']}, {len(after['lines'])} lines")
    counts = totals(state)
    check(not any(counts[t] for t in ("entities", "entity_identifiers", "watchlist", "documents")),
          "the run database still has no company, identifier, watchlist row or document",
          ", ".join(f"{t}={n}" for t, n in counts.items()))
    check(not raw_listing(state), "RAW_DIR is still empty")


def j_add(state, w):
    """Add ANT through the page and follow the whole update."""
    if not precondition(company(state, "ANT") is None and not status(w)["update"]["running"],
                        "ANT is not in the run database and no update is running"):
        return
    with browser(state, "add") as (page, watch):
        page.goto(url_of(w))
        evid(state, "add", "before", page, view(state))
        submit(page, "ant", "Nasdaq")  # lowercase: the server must accept it
        found = until(lambda: company(state, "ANT"), 60)
        check(bool(found), "ANT is stored in the run database", str(found and found[1]))
        if not found:
            return
        eid, name = found
        want("the page says it added the company",
             lambda: expect(message(page)).to_have_text(f"Added {name}."))
        check("Anthropic" in name, "the company is Anthropic", name)
        want("while it runs: the heading says Loading filings...",
             lambda: expect(title(page, "Loading filings...")).to_be_visible())
        want("while it runs: Add company is disabled", lambda: expect(add_button(page)).to_be_disabled())
        want(f"while it runs: Delete {name} is disabled",
             lambda: expect(delete_button(page, name)).to_be_disabled())
        want("while it runs: progress lines are shown",
             lambda: expect(page.get_by_text("LedgerLens update - ")).to_be_visible())
        evid(state, "add", "running", page, view(state))
        d = api(w, "DELETE", f"/api/companies/{eid}")
        p = api(w, "POST", "/api/companies", json={"ticker": "ANT", "exchange": "Nasdaq"})
        check(d.status_code == 409 and p.status_code == 409,
              "during the update a DELETE and a POST sent to the API answer 409",
              f"DELETE {d.status_code} {d.json().get('error')!r}, POST {p.status_code}")
        check(company(state, "ANT") is not None, "the refused DELETE removed nothing")
        want("the update ends with the heading Finished",
             lambda: expect(title(page, "Finished")).to_be_visible(timeout=UPDATE_WAIT * 1000))
        s = status(w)["update"]
        if SEC_BLOCK.search("\n".join(s["lines"])):
            raise SecStop("the update's output says the SEC is blocking")
        check(s["exit_code"] == 0, "the update's exit code is 0",
              f"{s['exit_code']}; last line: {(s['lines'] or [''])[-1]!r}")
        info("progress lines: " + " | ".join(x for x in s["lines"] if x)[:600])
        st = stats(state, eid)
        evid(state, "add", "finished", page, view(state) + f"\nANT stats: {st}")

        cells = row_of(page, "ANT").get_by_role("cell").all_inner_texts()
        expected = ["ANT", name, str(st["documents"]), "0", st["newest"], "Delete"]
        check(cells == expected, "the row shows ticker, name, documents (= database count), 0 still "
              "loading and the newest filing date", f"page {cells}, database {expected}")
        check(st["documents"] > 0 and st["loaded"] == st["documents"] and st["failed"] == 0,
              "every document is parsed and indexed, none failed",
              f"{st['loaded']} loaded of {st['documents']}, {st['failed']} failed")
        check(st["blocks"] > 0 and st["passages"] > 0, "blocks and passages exist",
              f"{st['blocks']} blocks, {st['passages']} passages, {st['figures']} figures, "
              f"{st['trades']} insider trades")
        check_raw(state, "add", "raw")
        first_docs = snapshot_company(state, eid)["docs"]

        page.reload()
        want("after reloading, the same row is shown", lambda: expect(
            row_of(page, "ANT").get_by_role("cell")).to_have_text(expected))
        evid(state, "add", "reloaded", page)

        submit(page, "ANT", "Nasdaq")
        want("adding ANT again: the page says Added again",
             lambda: expect(message(page)).to_have_text(f"Added {name}."))
        s, seen = wait_update(w)
        check(seen and s["update"]["exit_code"] == 0, "adding ANT again: its update ran and ended with 0",
              f"seen running: {seen}, code {s['update']['exit_code']}")
        check(one(state, "SELECT count(*) FROM entities") == 1
              and one(state, "SELECT count(*) FROM entity_identifiers WHERE scheme = 'cik'") == 1
              and one(state, "SELECT count(*) FROM watchlist") == 1,
              "adding ANT again made no second entity, identifier or watchlist row")
        check(snapshot_company(state, eid)["docs"] == first_docs,
              "adding ANT again added no document and removed none", f"{len(first_docs)} documents")
        evid(state, "add", "added-again", page, view(state))
        watch.no_errors("the add flow")
    settle(w)


def j_delete(state, w):
    """Delete ANT with SPCX alongside: cancel, escape, confirm; then everything about both."""
    ant = company(state, "ANT")
    if not precondition(bool(ant) and stats(state, ant[0])["documents"] > 0,
                        "ANT is in the run database with documents (run `add` first)"):
        return
    with browser(state, "delete") as (page, watch):
        page.goto(url_of(w))
        if company(state, "SPCX") is None:
            check(True, "setup: adding SPCX (about 28 documents) through the page")
            add_loaded(state, w, page, watch, "SPCX", "Nasdaq")
            page.reload()
        spcx = company(state, "SPCX")
        ant_stats, spcx_stats = stats(state, ant[0]), (stats(state, spcx[0]) if spcx else {})
        if not precondition(bool(spcx) and spcx_stats["documents"] > 0 and spcx_stats["loaded"] ==
                            spcx_stats["documents"] and ant_stats["loaded"] == ant_stats["documents"],
                            "ANT and SPCX are both loaded", f"ANT {ant_stats['documents']} documents, "
                            f"SPCX {spcx_stats['documents'] if spcx else 'missing'}"):
            return
        eid, name = ant
        v, o = snapshot_company(state, eid), snapshot_company(state, spcx[0])
        totals0, raw0, size0 = totals(state), raw_listing(state), db_size(state)
        evid(state, "delete", "before", page, view(state) + f"\ndatabase size: {size0} bytes")

        def open_dialog():
            delete_button(page, name).click()
            return page.get_by_role("dialog")

        want("before the delete the Finished panel of an earlier update is shown",
             lambda: expect(title(page, "Finished")).to_be_visible())
        dialog = open_dialog()
        want("the dialog names the company",
             lambda: expect(dialog.get_by_role("heading", name=f"Delete {name}?", exact=True)).to_be_visible())
        want("the dialog says how many documents go",
             lambda: expect(dialog).to_contain_text(f"its {ant_stats['documents']} documents"))
        evid(state, "delete", "dialog", page)
        for how in ("Cancel", "Escape"):
            if how == "Cancel":
                dialog.get_by_role("button", name="Cancel", exact=True).click()
            else:
                dialog = open_dialog()
                expect(dialog).to_be_visible()
                page.keyboard.press("Escape")
            want(f"{how}: the dialog closes", lambda: expect(page.get_by_role("dialog")).to_be_hidden())
            page.wait_for_timeout(500)  # a delete, if one were sent, goes out at once and is seen below
            want(f"{how}: the company is still listed", lambda: expect(row_of(page, "ANT")).to_have_count(1))
            check(totals(state) == totals0 and raw_listing(state) == raw0,
                  f"{how}: the database and RAW_DIR are unchanged")
            check(not any(m == "DELETE" for m, _ in watch.sent), f"{how}: no DELETE request was sent")
            check(page.get_by_role("button", name="Add company").is_enabled(),
                  f"{how}: the page is usable again")
        dialog = open_dialog()
        dialog.get_by_role("button", name="Delete", exact=True).click()
        want("the page says the company was deleted and the disk space is free again",
             lambda: expect(message(page)).to_have_text(f"Deleted {name}. Its disk space is free again."))
        want("the row is gone", lambda: expect(row_of(page, "ANT")).to_have_count(0))
        want("the Finished panel of the earlier update is gone", lambda: expect(
            page.locator("#update")).to_be_hidden())
        cleared = status(w)["update"]
        check(cleared == {"running": False, "exit_code": None, "lines": []},
              "the server forgot the earlier update, so a reload agrees",
              f"exit code {cleared['exit_code']}, {len(cleared['lines'])} lines")
        want("SPCX is still listed", lambda: expect(row_of(page, "SPCX")).to_have_count(1))
        size1 = db_size(state)
        evid(state, "delete", "deleted", page, view(state) + f"\ndatabase size: {size1} bytes")
        report(delete_findings(state, v, o, totals0, raw0))
        check(size1 < size0, "the database is smaller after the delete (the space was given back)",
              f"before {size0} bytes, after {size1} bytes")
        again = api(w, "DELETE", f"/api/companies/{eid}")
        check(again.status_code == 404, "deleting it again through the API answers 404",
              f"{again.status_code} {again.json()}")
        watch.no_errors("the delete flow")

        info("re-adding ANT through the page")
        new = add_loaded(state, w, page, watch, "ANT", "Nasdaq")
        st = stats(state, new) if new else {}
        check(bool(new) and new != eid and st["documents"] > 0 and st["loaded"] == st["documents"]
              and st["failed"] == 0 and st["passages"] > 0,
              "re-added ANT loads fully (all documents parsed and indexed, passages exist)",
              f"{st}; documents before the delete: {ant_stats['documents']}")
        check_raw(state, "delete", "raw-after-readd")
        want("the row is back", lambda: expect(row_of(page, "ANT")).to_have_count(1))
        evid(state, "delete", "re-added", page, view(state))
        watch.no_errors("the re-add")
    settle(w)


def j_inactive(state, w):
    """A company removed from the watchlist shows as no longer updated and can be reactivated."""
    spcx = company(state, "SPCX")
    if not precondition(bool(spcx) and stats(state, spcx[0])["documents"] > 0,
                        "SPCX is in the run database with documents (run `delete` first)"):
        return
    eid, name = spcx
    before = snapshot_company(state, eid)
    code, out = run_ll(state, "run", "--feature", "web/inactive", "--step", "watch-remove",
                       "--expect-exit", "0", "--expect", "stopped watching", "--", "watch", "remove", "SPCX")
    check(code == 0, "the CLI's `watch remove SPCX` worked",
          next((x for x in out.splitlines() if "stopped watching" in x), out.strip()[-200:]))
    with browser(state, "inactive") as (page, watch):
        page.goto(url_of(w))
        want("the row says (no longer updated)", lambda: expect(
            row_of(page, "SPCX").get_by_role("cell").nth(1)).to_have_text(f"{name} (no longer updated)"))
        check(snapshot_company(state, eid)["docs"] == before["docs"], "its documents are all still there")
        evid(state, "inactive", "removed", page, view(state))
        info("reactivating SPCX by adding it again")
        submit(page, "SPCX", "Nasdaq")
        want("the page says Added", lambda: expect(message(page)).to_have_text(
            re.compile(rf"^Added {re.escape(name)}\.$")))
        s, seen = wait_update(w)
        check(seen and s["update"]["exit_code"] == 0, "the update ran and ended with 0",
              f"seen running: {seen}, code {s['update']['exit_code']}")
        want("the row is active again", lambda: expect(
            row_of(page, "SPCX").get_by_role("cell").nth(1)).to_have_text(name))
        after = snapshot_company(state, eid)
        check(after["docs"] == before["docs"] and after["blocks"] == before["blocks"]
              and after["held"] == before["held"], "its data is intact (same documents, blocks and rows)",
              f"{len(after['docs'])} documents")
        check(one(state, "SELECT active FROM watchlist WHERE entity_id = %s", (eid,)) is True
              and one(state, "SELECT count(*) FROM entities WHERE name = %s", (name,)) == 1,
              "it is active in the watchlist and there is still one entity")
        check_raw(state, "inactive", "raw")
        evid(state, "inactive", "reactivated", page, view(state))
        watch.no_errors("the inactive journey")
    settle(w)


def j_foreign(state, w):
    """A company that files 20-F or 6-K is added, with a visible note that those are not collected."""
    if not precondition(company(state, "AZN") is None, "AZN is not in the run database"):
        return
    listed = sec_exchange("AZN")
    usable = [x for x in ("NYSE", "Nasdaq", "CBOE", "TXSE", "OTC") if x in listed]
    if not precondition(bool(usable), "the SEC lists AZN on an exchange the page offers",
                        f"SEC lists {listed}"):
        return
    with browser(state, "foreign") as (page, watch):
        page.goto(url_of(w))
        submit(page, "AZN", usable[0])
        want("the page says Added and shows a Note about filings not collected",
             lambda: expect(message(page)).to_have_text(re.compile(
                 r"^Added .+\.\nNote: \d+ filings skipped \(.*\): "
                 r"these forms are not collected\.$")))
        info("message: " + message(page).inner_text().replace("\n", " / "))
        evid(state, "foreign", "note", page, view(state))
        s, seen = wait_update(w)
        check(seen and s["update"]["exit_code"] == 0, "the update ran and ended with 0",
              f"seen running: {seen}, code {s['update']['exit_code']}")
        found = company(state, "AZN")
        want("AZN is listed", lambda: expect(row_of(page, "AZN")).to_have_count(1))
        st = stats(state, found[0]) if found else {}
        check(bool(found) and st["failed"] == 0 and st["loaded"] == st["documents"],
              "whatever was collected for AZN is loaded", f"{st}")
        evid(state, "foreign", "finished", page, view(state))
        watch.no_errors("the foreign filer")
    settle(w)


def j_security(state, w):
    """Other websites, wrong host names, script in a name, and who may connect."""
    found = q(state, "SELECT e.id, e.name FROM entities e ORDER BY (SELECT count(*) FROM documents d "
                     "WHERE d.entity_id = e.id), e.id LIMIT 1")
    if not precondition(bool(found), "the run database has a company (run `add` first)"):
        return
    eid, name = found[0]
    sent = httpx.get(url_of(w), headers={"Host": "evil.example"}, timeout=10)
    check(sent.status_code == 400, "a request with another Host name is refused", f"HTTP {sent.status_code}")
    ok_host = httpx.get(url_of(w), headers={"Host": f"localhost:{w['port']}"}, timeout=10)
    check(ok_host.status_code == 200, "the host name localhost still works", f"HTTP {ok_host.status_code}")
    before = view(state)
    plain = api(w, "POST", "/api/companies", content=json.dumps({"ticker": "JNJ", "exchange": "NYSE"}),
                headers={"content-type": "text/plain"})
    check(plain.status_code == 415, "a POST with content type text/plain answers 415", f"HTTP {plain.status_code}")
    check(view(state) == before and not status(w)["update"]["running"],
          "nothing was stored or started by the refused requests")
    addresses = listen_addresses(w["pid"])
    check(bool(addresses) and all(x.startswith("127.0.0.1:") for x in addresses),
          "the page listens on 127.0.0.1 only (lsof)", ", ".join(addresses))

    class Other(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<!doctype html><title>other origin</title><p>another website"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with browser(state, "security") as (page, watch):
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            check(page.url.split("/")[2] != f"127.0.0.1:{w['port']}", "the test page is on another origin",
                  f"port {server.server_port}")
            results = page.evaluate("""async ({base, id}) => {
              const out = {};
              const attempt = async (key, url, options) => {
                try { const r = await fetch(url, options); out[key] = `answered ${r.status}, ${r.type}`; }
                catch (e) { out[key] = `blocked (${e.name})`; }
              };
              await attempt("POST json", base + "/api/companies", {method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({ticker: "JNJ", exchange: "NYSE"})});
              await attempt("DELETE", base + "/api/companies/" + id, {method: "DELETE"});
              await attempt("read the list", base + "/api/status", {});
              await attempt("POST text/plain without CORS", base + "/api/companies", {method: "POST",
                mode: "no-cors", headers: {"Content-Type": "text/plain"},
                body: JSON.stringify({ticker: "JNJ", exchange: "NYSE"})});
              return out;
            }""", {"base": f"http://127.0.0.1:{w['port']}", "id": eid})
            for key in ("POST json", "DELETE", "read the list"):
                check(results[key].startswith("blocked"), f"cross-origin {key} is blocked by the browser",
                      results[key])
            check(results["POST text/plain without CORS"] == "answered 0, opaque",
                  "cross-origin text/plain POST reaches the server but its answer stays opaque",
                  results["POST text/plain without CORS"])
            evid(state, "security", "other-origin", page, "\n".join(f"{k}: {v}" for k, v in results.items()))
            watch.no_errors("the other website", allow=("CORS", "ERR_FAILED", "status of 415", "Failed to fetch"))
    finally:
        server.shutdown()
    check(view(state) == before and not status(w)["update"]["running"],
          "after the cross-origin attempts nothing changed in the run database or RAW_DIR")

    payload = "<img src=x onerror=\"window.__pwned=1\"><script>window.__pwned=2</script> &amp; \"quoted\""
    info(f"SCAFFOLDING: the name of company {eid} is changed by an UPDATE in the run database only, "
         "and restored afterwards")
    try:
        with psycopg.connect(ll.run_url(state["db"])) as c:
            c.execute("UPDATE entities SET name = %s WHERE id = %s", (payload, eid))
        with browser(state, "security") as (page, watch):
            page.goto(url_of(w))
            want("a name with HTML is shown as text", lambda: expect(
                page.get_by_text(payload, exact=True)).to_be_visible())
            check(page.evaluate("typeof window.__pwned") == "undefined", "no script of the name ran")
            check(page.get_by_role("img").count() == 0, "no element was made from the name")
            delete_button(page, payload).click()
            want("the dialog also shows it as text", lambda: expect(
                page.get_by_role("dialog").get_by_role("heading")).to_have_text(f"Delete {payload}?"))
            evid(state, "security", "html-name-dialog", page, "SCAFFOLDING: name set by SQL")
            page.get_by_role("button", name="Cancel", exact=True).click()
            check(page.evaluate("typeof window.__pwned") == "undefined", "no script ran after the dialog")
            watch.no_errors("the HTML name")
    finally:
        with psycopg.connect(ll.run_url(state["db"])) as c:
            c.execute("UPDATE entities SET name = %s WHERE id = %s", (name, eid))
    check(one(state, "SELECT name FROM entities WHERE id = %s", (eid,)) == name,
          "the name was restored", name)


def j_layout(state, w):
    """The page at 1280 and 375 px, light and dark, with and without the dialog."""
    found = q(state, COMPANIES_SQL)
    if not precondition(bool(found), "the run database has a company"):
        return
    lum = {}
    for width in (1280, 375):
        for scheme in ("light", "dark"):
            tag = f"{width}-{scheme}"
            with browser(state, "layout", width, scheme) as (page, watch):
                page.goto(url_of(w))
                want(f"{tag}: the table has rows", lambda: expect(page.get_by_role("row")).not_to_have_count(1))
                evid(state, "layout", f"page-{tag}", page)
                sw, iw = page.evaluate("[document.documentElement.scrollWidth, window.innerWidth]")
                check(sw <= iw, f"{tag}: no horizontal scroll of the page", f"content {sw} px, window {iw} px")
                inside = page.evaluate("""() => [...document.querySelectorAll('input, select, button')]
                  .filter(e => e.offsetParent && !e.closest('table'))
                  .every(e => { const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; })""")
                check(inside, f"{tag}: the form's fields and button are inside the window")
                r, g, b = (int(x) for x in re.findall(r"\d+", page.evaluate(
                    "getComputedStyle(document.body).backgroundColor"))[:3])
                lum[tag] = (r + g + b) / 3
                check(lum[tag] > 200 if scheme == "light" else lum[tag] < 60,
                      f"{tag}: the background follows the {scheme} setting", f"brightness {lum[tag]:.0f}")
                table = page.evaluate("(() => { const s = document.querySelector('.scroll'); "
                                      "return [s.scrollWidth, s.clientWidth]; })()")
                check(table[0] <= table[1], f"{tag}: the table does not scroll sideways in its box",
                      f"the table needs {table[0]} px in a box of {table[1]} px")
                seen = page.evaluate("""() => { const box = document.querySelector('.scroll').getBoundingClientRect();
                  const b = [...document.querySelectorAll('button.delete')].filter(e => e.offsetParent);
                  return [b.filter(e => { const r = e.getBoundingClientRect();
                    return r.left >= box.left && r.right <= box.right; }).length, b.length]; }""")
                check(seen[1] > 0 and seen[0] == seen[1],
                      f"{tag}: every Delete button is visible inside the table's box",
                      f"{seen[0]} of {seen[1]}")
                heads = page.evaluate("""() => [...document.querySelectorAll('th')]
                  .filter(e => e.offsetParent).map(e => e.textContent)""")
                check(heads == (["Ticker", "Company", "Documents", ""] if width < 600 else
                                ["Ticker", "Company", "Documents", "Still loading", "Newest filing", ""]),
                      f"{tag}: the columns shown fit the width", str(heads))
                delete_button(page, found[0][3]).click()
                dialog = page.get_by_role("dialog")
                expect(dialog).to_be_visible()
                box = dialog.bounding_box()
                vp = page.viewport_size
                check(box["x"] >= 0 and box["y"] >= 0 and box["x"] + box["width"] <= vp["width"]
                      and box["y"] + box["height"] <= vp["height"], f"{tag}: the dialog fits in the window",
                      f"dialog {box['width']:.0f}x{box['height']:.0f} at {box['x']:.0f},{box['y']:.0f} in "
                      f"{vp['width']}x{vp['height']}")
                left, right = box["x"], vp["width"] - box["x"] - box["width"]
                check(left >= 16 and right >= 16, f"{tag}: the dialog keeps 16 px from both edges",
                      f"left {left:.0f} px, right {right:.0f} px")
                evid(state, "layout", f"dialog-{tag}", page)
                dialog.get_by_role("button", name="Cancel", exact=True).click()
                watch.no_errors(tag)


def busy_delete(state, w):
    """(e) Delete while another connection reads the table the page must rewrite: the page waits for
    its 30 s lock_timeout, gives up on handing the space back, and says so. ANT is deleted (SPCX is
    the bystander, added through the page if missing); `update_with_problems` re-adds ANT."""
    ant = company(state, "ANT")
    if not precondition(bool(ant) and stats(state, ant[0])["documents"] > 0 and lock_held() is None
                        and not LOCK.exists(), "(e) ANT is in the run database with documents and no lock exists"):
        return
    eid, name = ant
    with browser(state, "failures") as (page, watch):
        page.goto(url_of(w))
        if company(state, "SPCX") is None:
            info("(e) setup: adding SPCX (the other company) through the page")
            add_loaded(state, w, page, watch, "SPCX", "Nasdaq")
            page.reload()
        spcx = company(state, "SPCX")
        if not precondition(bool(spcx) and stats(state, spcx[0])["documents"] > 0,
                            "(e) SPCX is in the run database with documents"):
            return
        v, o = snapshot_company(state, eid), snapshot_company(state, spcx[0])
        totals0, raw0 = totals(state), raw_listing(state)
        reader = psycopg.connect(ll.run_url(state["db"]))  # an agent reading: a transaction left open
        try:
            reader.execute("SELECT count(*) FROM passages").fetchone()
            check(one(state, "SELECT count(*) FROM pg_locks WHERE relation = 'passages'::regclass AND "
                             "granted AND mode = 'AccessShareLock'") >= 1,
                  "(e) another connection holds a read lock on passages")
            delete_button(page, name).click()
            page.get_by_role("dialog").get_by_role("button", name="Delete", exact=True).click()
            began = time.time()
            want("(e) while it waits: the page says Deleting", lambda: expect(message(page)).to_have_text(
                f"Deleting {name}. This can take a moment..."))
            waiting = until(lambda: one(state, "SELECT count(*) FROM pg_locks WHERE relation = "
                                               "'passages'::regclass AND NOT granted") >= 1, 20)
            check(bool(waiting), "(e) the page's space-giving-back step waits for our lock (pg_locks)")
            times, codes = [], []
            for _ in range(3):
                t = time.time()
                r = httpx.get(url_of(w, "/api/status"), timeout=20)
                times.append(time.time() - t)
                codes.append(r.status_code)
                time.sleep(1.5)
            still = not any(m == "DELETE" for m, _, _ in watch.answers)
            check(still and codes == [200] * 3 and max(times) < 5,
                  "(e) meanwhile /api/status still answers quickly and the delete is still waiting",
                  f"HTTP {codes}, slowest {max(times):.2f} s, {time.time() - began:.0f} s since the click")
            check(company(state, "ANT") is None and lock_held() == f"pid {w['pid']}",
                  "(e) meanwhile the company is already gone and the page holds the update lock",
                  lock_held() or "no lock")
            evid(state, "failures", "e-waiting", page, view(state))
            try:
                expect(message(page)).to_have_text(
                    f"Deleted {name}. The database was in use, so it keeps the space and reuses it "
                    "for new filings.", timeout=90_000)
                check(True, "(e) the page says the company was deleted and the database was in use")
            except (PWError, AssertionError) as e:
                check(False, "(e) the page says the company was deleted and the database was in use",
                      " ".join(ll.redact(str(e)).split())[:240])
            waited = time.time() - began
            check(25 <= waited < 80, "(e) the page gave up after about its 30 s lock timeout",
                  f"{waited:.0f} s from the click")
        finally:
            reader.rollback()
            reader.close()
        check(one(state, "SELECT count(*) FROM pg_locks WHERE relation = 'passages'::regclass AND "
                         "mode = 'AccessShareLock' AND pid <> pg_backend_pid()") == 0,
              "(e) our read lock is released")
        want("(e) the row is gone", lambda: expect(row_of(page, "ANT")).to_have_count(0))
        want("(e) the other company is still listed", lambda: expect(row_of(page, "SPCX")).to_have_count(1))
        want("(e) the page is usable again: Add company is enabled", lambda: expect(add_button(page)).to_be_enabled())
        want("(e) the page is usable again: Delete SPCX is enabled",
             lambda: expect(delete_button(page, spcx[1])).to_be_enabled())
        check(lock_held() is None and not LOCK.exists(), "(e) the update lock is released")
        cleared = status(w)["update"]
        check(cleared == {"running": False, "exit_code": None, "lines": []},
              "(e) the server forgot the earlier update, so a reload agrees")
        report({"(e) " + k: x for k, x in delete_findings(state, v, o, totals0, raw0).items()})
        evid(state, "failures", "e-deleted-busy", page, view(state))
        watch.no_errors("(e)")


def update_with_problems(state, w):
    """(f) An update that ends with an exit code other than 0 and 3. A second isolated page runs with
    RAW_DIR pointing at a path that is a file, not a folder, so keeping the first original fails
    for real; the real SEC answers, nothing else is touched. Then, with the fault gone, the main
    page adds ANT again and it loads in full (this also puts ANT back after (e))."""
    if not precondition(company(state, "ANT") is None and lock_held() is None and not LOCK.exists()
                        and not status(w)["update"]["running"],
                        "(f) ANT is not in the run database (deleted in (e)), no lock, no update running"):
        return
    fault = ll.SCRATCH / state["run"] / "rawfault"
    fault.mkdir()
    (fault / "raw").write_text("not a folder\n")
    raw0 = raw_listing(state)
    p, port = spawn(state, w, "web-rawfault.log", ll.env_for(state) | {"RAW_DIR": str(fault / "raw")})
    other = {"port": port}
    try:
        if not wait_ready(p, port):
            check(False, "(f) the page with the unusable RAW_DIR started")
            return
        with browser(state, "failures") as (page, watch):
            page.goto(url_of(other))
            submit(page, "ANT", "Nasdaq")
            want("(f) the page says it added the company", lambda: expect(message(page)).to_have_text(
                re.compile(r"^Added .+\.$")))
            s, seen = wait_update(other)
            code = s["update"]["exit_code"]
            check(seen and code not in (None, 0, 3), "(f) the update ran and ended with a code other than 0 and 3",
                  f"code {code}, seen running: {seen}")
            want("(f) the heading says Finished with problems", lambda: expect(title(
                page, "Finished with problems. Add the company again to retry.")).to_be_visible())
            panel = page.locator("#lines").inner_text()
            check("Problems:" in panel and "Downloading documents:" in panel,
                  "(f) the panel says what went wrong", " / ".join(
                      x.strip() for x in panel.splitlines() if "Downloading documents" in x)[:200])
            want("(f) the company is still listed", lambda: expect(row_of(page, "ANT")).to_have_count(1))
            want("(f) buttons are enabled again: Add company", lambda: expect(add_button(page)).to_be_enabled())
            found = company(state, "ANT")
            want(f"(f) buttons are enabled again: Delete {found and found[1]}",
                 lambda: expect(delete_button(page, found[1])).to_be_enabled())
            st = stats(state, found[0]) if found else {}
            check(bool(found) and st["documents"] > 0 and st["loaded"] == 0,
                  "(f) ANT's filings are queued, none loaded yet", f"{st}")
            check(raw_listing(state) == raw0 and (fault / "raw").is_file(),
                  "(f) no original was written anywhere (the run's RAW_DIR is untouched)")
            check(lock_held() is None and not LOCK.exists(), "(f) the update lock is released")
            evid(state, "failures", "f-finished-with-problems", page, view(state))
            watch.no_errors("(f)")
    finally:
        until(lambda: not status(other)["update"]["running"] if command_of(p.pid) else True, 600, 2)
        info(f"(f) {stop_page(p.pid, port)}")
        shutil.rmtree(fault, ignore_errors=True)
    with browser(state, "failures") as (page, watch):
        page.goto(url_of(w))
        want("(f) the main page also lists ANT with its filings still waiting",
             lambda: expect(row_of(page, "ANT")).to_have_count(1))
        new = add_loaded(state, w, page, watch, "ANT", "Nasdaq")
        want("(f) with the fault removed the update ends with the heading Finished",
             lambda: expect(title(page, "Finished")).to_be_visible())
        st = stats(state, new) if new else {}
        check(bool(new) and st["documents"] > 0 and st["loaded"] == st["documents"] and st["failed"] == 0
              and st["passages"] > 0, "(f) adding again loads ANT in full", f"{st}")
        check_raw(state, "failures", "raw-after-retry")
        evid(state, "failures", "f-retried", page, view(state))
        watch.no_errors("(f) retry")
    settle(w)


def j_failures(state, w):
    """The page when its surroundings are wrong: no database, no SEC contact, no server, a lock."""
    # (a) a database that is not there
    secret = "Zq9SecretPw"
    p, port = spawn(state, w, "web-nodb.log", ll.env_for(state) | {
        "DATABASE_URL": f"postgresql://leakuser:{secret}@127.0.0.1:{free_port()}/leakdb"})
    other = {"port": port}
    try:
        if not wait_ready(p, port):
            check(False, "(a) the page without a database started")
        else:
            with browser(state, "failures") as (page, watch):
                page.goto(url_of(other))
                want("(a) database not reachable: the page says the database is not running",
                     lambda: expect(message(page)).to_have_text("The database is not running. Start LedgerLens.command."))
                body = httpx.get(url_of(other, "/api/status"), timeout=10)
                shown = page.locator("body").inner_text() + body.text
                check(body.status_code == 503 and not any(x in shown for x in (secret, "leakuser", "leakdb", "postgresql://")),
                      "(a) the answer is HTTP 503 and carries no credentials, user or database name",
                      f"HTTP {body.status_code}: {body.text}")
                evid(state, "failures", "a-no-database", page)
                watch.no_errors("(a)", allow=("status of 503",))
    finally:
        info(f"(a) {stop_page(p.pid, port)}")
    # (b) no SEC contact
    p, port = spawn(state, w, "web-nouseragent.log", ll.env_for(state) | {"SEC_USER_AGENT": ""})
    other = {"port": port}
    try:
        if not wait_ready(p, port):
            check(False, "(b) the page without SEC_USER_AGENT started")
        else:
            before = view(state)
            with browser(state, "failures") as (page, watch):
                page.goto(url_of(other))
                submit(page, "ANT", "Nasdaq")
                want("(b) no SEC contact: the page says SEC_USER_AGENT is not set",
                     lambda: expect(message(page)).to_contain_text("SEC_USER_AGENT is not set"))
                text = message(page).inner_text()
                check("Traceback" not in text and len(text) < 300, "(b) the message is short and has no traceback",
                      text)
                evid(state, "failures", "b-no-user-agent", page)
                watch.no_errors("(b)", allow=("status of 400",))
            check(view(state) == before, "(b) nothing changed in the run database")
    finally:
        info(f"(b) {stop_page(p.pid, port)}")
    # (c) the server stops while the page is open
    p, port = spawn(state, w, "web-stopped.log")
    other = {"port": port}
    try:
        if not wait_ready(p, port):
            check(False, "(c) the page to be stopped started")
        else:
            with browser(state, "failures") as (page, watch):
                page.goto(url_of(other))
                want("(c) the page is open and shows the companies",
                     lambda: expect(page.get_by_role("cell").first).to_be_visible())
                info(f"(c) {stop_page(p.pid, port)}")
                submit(page, "ANT", "Nasdaq")
                want("(c) server gone: the page says LedgerLens is not running",
                     lambda: expect(message(page)).to_have_text("LedgerLens is not running. Start LedgerLens.command."))
                want("(c) Add is usable again afterwards", lambda: expect(add_button(page)).to_be_enabled())
                evid(state, "failures", "c-server-stopped", page)
                watch.no_errors("(c)", allow=("ERR_CONNECTION_REFUSED", "Failed to fetch"))
    finally:
        stop_page(p.pid, port)
    # (d) another update holds the lock
    ant = company(state, "ANT")
    if not precondition(bool(ant) and lock_held() is None and not LOCK.exists(),
                        "(d) ANT is in the run database and no lock exists"):
        return
    eid, name = ant
    docs = stats(state, eid)["documents"]
    helper = subprocess.Popen(["sleep", "600"])
    w["helper_pid"] = helper.pid
    save_web(state, w)
    held = f"{helper.pid}|{started_at(helper.pid)}"
    try:
        os.symlink(held, LOCK)
        with browser(state, "failures") as (page, watch):
            page.goto(url_of(w))
            delete_button(page, name).click()
            page.get_by_role("dialog").get_by_role("button", name="Delete", exact=True).click()
            want("(d) another update holds the lock: Delete is refused with the update message",
                 lambda: expect(message(page)).to_have_text(
                     "An update is running. Wait for it to finish, then delete the company."))
            check(stats(state, eid)["documents"] == docs and company(state, "ANT") is not None,
                  "(d) the company and its documents are still there")
            evid(state, "failures", "d-delete-refused", page)
            submit(page, "ANT", "Nasdaq")
            want("(d) adding says Added", lambda: expect(message(page)).to_have_text(
                f"Added {name}."))
            want("(d) the update says another update was already running", lambda: expect(title(
                page, "Another update was already running. When it ends, add the company again to load "
                "its filings.")).to_be_visible(timeout=60_000))
            s = status(w)["update"]
            check(s["exit_code"] == 3 and any("already running" in x for x in s["lines"]),
                  "(d) the update ended with code 3 and says so", f"code {s['exit_code']}")
            want("(d) the company is still listed", lambda: expect(row_of(page, "ANT")).to_have_count(1))
            check(LOCK.is_symlink() and os.readlink(LOCK) == held, "(d) the other update's lock was left alone")
            evid(state, "failures", "d-add-while-locked", page, view(state))
            watch.no_errors("(d)", allow=("status of 409",))
    finally:
        if LOCK.is_symlink() and os.readlink(LOCK) == held:
            LOCK.unlink()
        helper.terminate()
        helper.wait(10)
        w.pop("helper_pid", None)
        save_web(state, w)
    check(not LOCK.exists() and lock_held() is None, "(d) the lock is gone again and the helper process ended")
    busy_delete(state, w)
    update_with_problems(state, w)


def j_limit(state, w):
    """The 26th company is refused, nothing is started. Last: it leaves 25 active companies."""
    if not precondition(active_count(state) <= 25 and company(state, "JNJ") is None,
                        "at most 25 active companies and JNJ not present"):
        return
    for t in FILLERS:
        if active_count(state) >= 25:
            break
        code, out = run_ll(state, "run", "--feature", "web/limit", "--step", f"fill-{t}", "--", "watch",
                           "add", t, "--years", "0")
        if "blocked by SEC" in out:
            raise SecStop(out)
        if code:
            info(f"{t} could not be added by the CLI: skipped")
    if not precondition(active_count(state) == 25, "25 active companies", str(active_count(state))):
        return
    logs0, update0 = sorted(p.name for p in LOGS.glob("ledgerlens-*.log")), status(w)["update"]
    with browser(state, "limit") as (page, watch):
        page.goto(url_of(w))
        submit(page, "JNJ", "NYSE")
        want("the 26th company is refused with the page's own 25 message", lambda: expect(
            message(page)).to_have_text("You already follow 25 companies, the maximum. Delete one first."))
        want("Add is usable again", lambda: expect(add_button(page)).to_be_enabled())
        evid(state, "limit", "refused", page, view(state))
        page.wait_for_timeout(2500)  # an update, if one was started, shows up on the next refresh
        update1 = status(w)["update"]
        check(update1 == update0 and not update1["running"], "no update was started",
              f"running {update1['running']}, exit code {update1['exit_code']}")
        check(sorted(p.name for p in LOGS.glob("ledgerlens-*.log")) == logs0,
              "no update log was written in data/logs")
        check(company(state, "JNJ") is None and active_count(state) == 25,
              "JNJ was not stored and the list still has 25 active companies")
        watch.no_errors("the limit", allow=("status of 400",))


JOURNEYS = {"refusals": j_refusals, "add": j_add, "delete": j_delete, "inactive": j_inactive,
            "foreign": j_foreign, "security": j_security, "layout": j_layout,
            "failures": j_failures, "limit": j_limit}


def run_journey(state: dict, w: dict, name: str) -> tuple[int, int]:
    LINES.clear()
    start = len(RESULTS)
    print(f"\n=== journey {name}", flush=True)
    if guards(state, w):
        try:
            JOURNEYS[name](state, w)
        except SecStop:
            check(False, "the SEC did not block this client", "STOP: SEC is blocking; no more SEC work")
            raise
        except Exception as e:  # a journey that cannot go on is a FAIL, never a crash
            check(False, f"journey {name} ran to the end", f"{type(e).__name__}: "
                  f"{' '.join(ll.redact(str(e)).split())[:300]}")
            LINES.append(ll.redact(traceback.format_exc()))
    else:
        check(False, f"journey {name} not run: the guards failed, nothing was driven")
    mine = RESULTS[start:]
    LINES.append(f"RESULT: {mine.count(True)} PASS, {mine.count(False)} FAIL")
    print(LINES[-1], flush=True)
    ll.write_evidence(state, f"web/{name}", "result", "\n".join(LINES) + "\n")
    return mine.count(True), mine.count(False)


def cmd_journey(a):
    state = ll.load(a.run)
    w = load_web(state)
    names = list(JOURNEYS) if a.name == "all" else [a.name]
    summary = {}
    try:
        for name in names:
            summary[name] = run_journey(state, w, name)
    except SecStop:
        print("STOP: SEC is blocking this client. Do not retry for at least 10 minutes.", file=sys.stderr)
    print("\nsummary: " + "; ".join(f"{n} {p} PASS {f} FAIL" for n, (p, f) in summary.items())
          + (f"; not run: {[n for n in names if n not in summary]}" if len(summary) < len(names) else ""))
    sys.exit(0 if len(summary) == len(names) and not any(f for _, f in summary.values()) else 1)


# ---------------------------------------------------------------- negative control

def cmd_control(a):
    """Prove the delete checks can fail. Runs on wrong states made in the run database (the company
    the page deleted is deleted by the app's own function, but its files are left; or a figure of
    another company is removed). Destroys data of the run: use it after the journeys."""
    state = ll.load(a.run)
    w = load_web(state)
    LINES.clear()
    if not guards(state, w):
        sys.exit(1)
    rows = [r for r in q(state, COMPANIES_SQL) if r[4] > 0]
    if not precondition(len(rows) >= 2, "two companies with documents"):
        sys.exit(1)
    v, o = snapshot_company(state, rows[0][0]), snapshot_company(state, rows[1][0])
    totals0, raw0 = totals(state), raw_listing(state)
    rows_key, files_key, others_key = "no row of the deleted company is left in any table", \
        "its original files are gone from RAW_DIR", "the other company's rows are unchanged in every table"
    info("control 1: nothing was deleted")
    f = delete_findings(state, v, o, totals0, raw0)
    check(not f[rows_key][0] and not f[files_key][0] and not f["RAW_DIR lost only the deleted company's originals"][0]
          and f[others_key][0], "the checks FAIL when nothing was deleted (rows and files still there)",
          f"{sum(not ok for ok, _ in f.values())} of {len(f)} checks failed")
    info("control 2: rows deleted by the app's own function, originals left on disk (SCAFFOLDING, run database)")
    with connect(ll.run_url(state["db"])) as conn:
        delete_company(conn, v["eid"])
    f = delete_findings(state, v, o, totals0, raw0)
    check(f[rows_key][0] and f["every table lost exactly the deleted company's rows"][0] and not f[files_key][0],
          "the file check FAILS on a leftover original while the row checks PASS", f[files_key][1])
    for p in v["files"]:  # now delete the originals as the page does
        (Path(state["raw_dir"]) / p).unlink(missing_ok=True)
    f = delete_findings(state, v, o, totals0, raw0)
    check(all(ok for ok, _ in f.values()), "with the originals also gone, every check PASSES (the checks are not always red)",
          f"{sum(ok for ok, _ in f.values())} of {len(f)}")
    info("control 3: one block of the other company is lost (SCAFFOLDING, run database)")
    with psycopg.connect(ll.run_url(state["db"])) as c:
        c.execute("DELETE FROM blocks WHERE id = %s", (o["blocks"][0],))
    f = delete_findings(state, v, o, totals0, raw0)
    check(not f[others_key][0] and not f["every table lost exactly the deleted company's rows"][0],
          "the 'other company unchanged' checks FAIL when a bystander's row is lost",
          f"{f[others_key][1]}; {f['every table lost exactly the deleted company' + chr(39) + 's rows'][1]}")
    ll.write_evidence(state, "web/control", "negative-control", "\n".join(LINES) + "\n")
    sys.exit(0 if all(RESULTS) else 1)


def cmd_stop(a):
    state = ll.load(a.run)
    if not web_file(state).exists():
        print("no page recorded for this run: nothing to stop")
        return
    w = load_web(state)
    if command_of(w["pid"]) and ours(w["pid"], w["port"]) and not until(
            lambda: not status(w)["update"]["running"], 600, 2):
        print("warning: an update is still running after 10 minutes; stopping anyway")
    lines = []
    logged = set()
    for item in [{"pid": w["pid"], "port": w["port"], "log": "web-server.log"}, *w.get("extra", [])][::-1]:
        kids = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True).stdout
        children = [ln for ln in kids.splitlines() if ln.split(None, 2)[1] == str(item["pid"])]
        lines.append(f"pid {item['pid']} port {item['port']}: {stop_page(item['pid'], item['port'])}; "
                     f"children at that moment: {len(children)}")
        log = ll.SCRATCH / state["run"] / item["log"]
        if log.exists() and item["log"] not in logged:
            logged.add(item["log"])
            ll.write_evidence(state, "web", "server-" + item["log"].removesuffix(".log"),
                              ll.redact(log.read_text(errors="replace")) or "(empty: nothing logged)\n")
    if w.get("helper_pid") and command_of(w["helper_pid"]) == "sleep 600":
        os.kill(w["helper_pid"], signal.SIGTERM)
        lines.append("a leftover lock helper process was stopped")
        if LOCK.is_symlink() and os.readlink(LOCK).startswith(f"{w['helper_pid']}|"):
            LOCK.unlink()
    backup = ll.SCRATCH / state["run"] / "logs-backup"
    restored = [f.name for f in backup.glob("*.log") if not (LOGS / f.name).exists()]
    for name in restored:
        shutil.copy2(backup / name, LOGS / name)
    lines.append(f"data/logs: {len(restored)} log(s) of the user's that the updates' rotation deleted "
                 f"were put back; {len(list(LOGS.glob('ledgerlens-*.log')))} logs now")
    left = [x for x in [w["pid"], *(e["pid"] for e in w.get("extra", []))] if command_of(x)]
    ports = [x for x in [w["port"], *(e["port"] for e in w.get("extra", []))] if listener_pid(x)]
    answers, real_pid = real_page()
    lines += [f"processes left: {len(left)}; ports still listening: {len(ports)}",
              f"user's real page: {'answering' if answers else 'NOT ANSWERING'}, pid {real_pid} "
              f"({'same as at start' if real_pid == w['real_pid'] else 'DIFFERENT from ' + str(w['real_pid'])})",
              f"update lock: {lock_held() or 'none held'}"]
    out = "\n".join(lines)
    print(out)
    ll.write_evidence(state, "web", "stop", out + "\n")
    web_file(state).unlink()
    sys.exit(0 if not left and not ports and answers and real_pid == w["real_pid"] and not lock_held() else 1)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--run", help="run id; optional when exactly one run exists")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("start", cmd_start), ("doctor", cmd_doctor), ("control", cmd_control),
                     ("stop", cmd_stop)):
        sub.add_parser(name).set_defaults(fn=fn)
    s = sub.add_parser("journey")
    s.add_argument("name", choices=[*JOURNEYS, "all"])
    s.set_defaults(fn=cmd_journey)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

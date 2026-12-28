"""Local web page to add and delete companies. Listens on 127.0.0.1 only."""

import os
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from ledgerlens import watchlist
from ledgerlens.config import PROJECT_ROOT, settings
from ledgerlens.db import connect
from ledgerlens.edgar.client import EdgarClient
from ledgerlens.edgar.finder import Blocked, describe, get_json

HOST, PORT = "127.0.0.1", 8082
PAGE = Path(__file__).parent / "web.html"
UPDATE_COMMAND = [str(PROJECT_ROOT / "LedgerLens.command"), "--no-open"]
LOCK = PROJECT_ROOT / "data" / ".update.lock"  # the one LedgerLens.command takes
EXCHANGES_URL = "https://www.sec.gov/files/company_tickers_exchange.json"


class Updater:
    """Runs LedgerLens.command in the background, one at a time, and keeps what it prints."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.lines: list[str] = []
        self.exit_code: int | None = None

    def start(self) -> bool:
        """False if an update started here is still running."""
        with self._lock:
            if self.running:
                return False
            self.running, self.lines, self.exit_code = True, [], None
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def clear(self) -> None:
        """Forget the finished update, unless one is running."""
        with self._lock:
            if not self.running:
                self.lines, self.exit_code = [], None

    def _run(self) -> None:
        code = 1
        try:
            with subprocess.Popen(
                UPDATE_COMMAND,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            ) as process:
                for line in process.stdout:
                    self.lines.append(line.rstrip())
            code = process.returncode
        except OSError as e:
            self.lines.append(f"The update could not start: {e.strerror}")
        finally:
            self.exit_code, self.running = code, False


updater = Updater()


class UpdateRunning(Exception):
    pass


def _started(pid: str) -> str:
    """When the process started, as LedgerLens.command writes it; empty if it is not running."""
    env = os.environ | {"LC_ALL": "C", "TZ": "UTC"}  # or a live lock could look stale
    ps = subprocess.run(
        ["ps", "-o", "lstart=", "-p", pid], capture_output=True, text=True, env=env
    )
    return ps.stdout.strip()


@contextmanager
def update_lock():
    """Hold the lock of LedgerLens.command, so no update runs meanwhile. Raises UpdateRunning."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    if LOCK.is_symlink():
        pid, _, started = os.readlink(LOCK).partition("|")
        if started and _started(pid) == started:
            raise UpdateRunning
        LOCK.unlink(missing_ok=True)  # left by a run that crashed
    try:
        LOCK.symlink_to(f"{os.getpid()}|{_started(str(os.getpid()))}")
    except FileExistsError:
        raise UpdateRunning from None
    try:
        yield
    finally:
        LOCK.unlink(missing_ok=True)


def check_exchange(client: EdgarClient, ticker: str, exchange: str) -> None:
    """Raise ValueError unless SEC lists `ticker` on `exchange`."""
    data = get_json(client, EXCHANGES_URL)
    rows = [dict(zip(data["fields"], row, strict=True)) for row in data["data"]]
    listed = {r["exchange"] or "no exchange" for r in rows if r["ticker"] == ticker}
    if not listed:
        raise ValueError(f"No SEC company has ticker {ticker}")
    if exchange not in listed:
        raise ValueError(f"SEC lists {ticker} on {', '.join(sorted(listed))}, not on {exchange}")


def _add(ticker: str, exchange: str) -> dict:
    with EdgarClient() as client, connect() as conn:
        check_exchange(client, ticker, exchange)
        _, name, warning = watchlist.add_company(conn, client, ticker)
    return {"name": name, "warning": warning, "started": updater.start()}


def _delete(entity_id: int) -> dict:
    with update_lock():
        with connect() as conn:
            name, originals = watchlist.delete_company(conn, entity_id)
        for path in originals:
            (settings.raw_dir / path).unlink(missing_ok=True)
        updater.clear()
        return {"name": name, "space_freed": _shrink()}


def _shrink() -> bool:
    """Give the space of deleted rows back to the disk. False if the tables stayed in use; the
    database then reuses that space for new filings instead."""
    try:
        with connect() as conn:
            conn.commit()
            conn.autocommit = True  # VACUUM cannot run in a transaction
            conn.execute("SET lock_timeout = '30s'")
            # Parallel index builds need more shared memory than the container has.
            conn.execute("SET max_parallel_maintenance_workers = 0")
            conn.execute("SET maintenance_work_mem = '256MB'")
            conn.execute("VACUUM (FULL, ANALYZE) passages, blocks, figures, insider_trades")
    except psycopg.Error:
        return False
    return True


def _companies() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT e.id, w.active, (SELECT min(value) FROM entity_identifiers i "
            "        WHERE i.entity_id = e.id AND i.scheme = 'ticker'), e.name, "
            "       count(d.id), "
            "       count(d.id) FILTER (WHERE d.status IN ('queued', 'downloaded') "
            "                           OR (d.status = 'parsed' AND d.indexed_at IS NULL)), "
            "       to_char(max(d.published_at), 'YYYY-MM-DD') "
            "FROM watchlist w JOIN entities e ON e.id = w.entity_id "
            "LEFT JOIN documents d ON d.entity_id = e.id "
            "GROUP BY e.id, w.active ORDER BY w.active DESC, e.name"
        ).fetchall()
    keys = ("id", "active", "ticker", "name", "documents", "waiting", "newest")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def page(request: Request) -> HTMLResponse:
    return HTMLResponse(PAGE.read_text())


async def status(request: Request) -> JSONResponse:
    update = {
        "running": updater.running,
        "exit_code": updater.exit_code,
        "lines": list(updater.lines),
    }
    try:
        companies = await run_in_threadpool(_companies)
    except psycopg.OperationalError:
        return _error("The database is not running. Start LedgerLens.command.", 503)
    return JSONResponse({"companies": companies, "update": update})


async def add(request: Request) -> JSONResponse:
    # Another website cannot send this content type here without a CORS permission we never give.
    if request.headers.get("content-type") != "application/json":
        return _error("Send JSON", 415)
    try:
        body = await request.json()
        ticker, exchange = body["ticker"].strip().upper(), body["exchange"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return _error("Send a ticker and an exchange", 400)
    if not ticker:
        return _error("Write a ticker symbol", 400)
    if exchange == "LSE":
        return _error("London Stock Exchange companies are not supported yet", 400)
    if updater.running:
        return _error("An update is running. Wait for it to finish, then add the company.", 409)
    try:
        return JSONResponse(await run_in_threadpool(_add, ticker, exchange))
    except psycopg.OperationalError:
        return _error("The database is not running. Start LedgerLens.command.", 503)
    except (httpx.HTTPError, Blocked) as e:
        return _error(f"SEC request failed, {describe(e)}", 502)
    except watchlist.WatchlistFull:
        return _error(
            f"You already follow {watchlist.MAX_ACTIVE} companies, the maximum. Delete one first.",
            400,
        )
    except (ValueError, RuntimeError) as e:  # refused, or SEC_USER_AGENT is not set
        return _error(str(e), 400)


async def delete(request: Request) -> JSONResponse:
    # Another website cannot send DELETE here without a CORS permission we never give.
    busy = "An update is running. Wait for it to finish, then delete the company."
    if updater.running:
        return _error(busy, 409)
    try:
        return JSONResponse(await run_in_threadpool(_delete, request.path_params["id"]))
    except UpdateRunning:
        return _error(busy, 409)
    except ValueError as e:
        return _error(str(e), 404)
    except psycopg.OperationalError:
        return _error("The database is not running. Start LedgerLens.command.", 503)


app = Starlette(
    routes=[
        Route("/", page),
        Route("/api/status", status),
        Route("/api/companies", add, methods=["POST"]),
        Route("/api/companies/{id:int}", delete, methods=["DELETE"]),
    ],
    # Refuses other host names, so a website cannot reach this page by pointing its name here.
    middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])],
)


def serve() -> None:
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")

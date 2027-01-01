"""The MCP server over HTTP, for people who connect from their own AI. Same tools as the local one
(mcp_server.py). Every request stands alone (there are no sessions to keep or to lose) and must
carry a key; the calls of each key are counted and limited (access.py)."""

import functools
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager

import anyio
import psycopg
import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import ConnectionPool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, PlainTextResponse

from ledgerlens import access, mcp_server
from ledgerlens.config import settings
from ledgerlens.embedding import get_embedder
from ledgerlens.reader_role import CONNECT, connect_reader, prepare, reader_conninfo

log = logging.getLogger("ledgerlens.http")

MAX_BODY = 100_000  # bytes of one request; the longest valid tool call is far smaller
MAX_CALLS = 4  # tools running at once; the others wait
MAX_CALLS_PER_KEY = 2  # so that one person cannot keep everybody waiting
MAX_WAIT = 20  # seconds a call waits for its turn
LOCAL = ("127.0.0.1", "localhost")
KEY_ID = "ledgerlens.key_id"  # where a request carries the id of its key, once checked
POOL = {
    "min_size": 1,
    "timeout": 10,
    "check": ConnectionPool.check_connection,
    # Give up soon and start again with the next call: the waits between tries double, so with
    # the default the service stays down for minutes after the database is back.
    "reconnect_timeout": 3,
}
# Key checks have threads of their own: tools that wait for their turn cannot hold them up.
_threads = anyio.CapacityLimiter(5)
_turns = anyio.Semaphore(MAX_CALLS)
_turns_of_key = defaultdict(lambda: anyio.Semaphore(MAX_CALLS_PER_KEY))


class KeyCheck:
    """Nothing but /health is answered without an active key."""

    def __init__(self, app, keys: ConnectionPool):
        self.app, self.keys = app, keys

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/health":
            return await self.app(scope, receive, send)
        scheme, _, key = Headers(scope=scope).get("authorization", "").partition(" ")
        key_id = None
        if scheme.lower() == "bearer" and key.strip().startswith(access.PREFIX):
            try:
                key_id = await _ask(self.keys, access.find_key, key.strip())
            except psycopg.Error:
                return await JSONResponse(
                    {"error": "The service is not available now. Try again later."}, 503
                )(scope, receive, send)
        if key_id is None:
            return await JSONResponse(
                {"error": "A valid key is needed, sent as `Authorization: Bearer <key>`."},
                401,
                {"WWW-Authenticate": "Bearer"},
            )(scope, receive, send)
        await self.app({**scope, KEY_ID: key_id}, receive, send)


async def _ask(pool: ConnectionPool, fn, *args):
    def run():
        with pool.connection() as conn:
            return fn(conn, *args)

    return await anyio.to_thread.run_sync(run, limiter=_threads)


@asynccontextmanager
async def _turn(key_id: int):
    """Wait for a turn to run a tool: first among the calls of the key, then among all. Waiting
    takes no thread. TimeoutError after MAX_WAIT."""
    with anyio.move_on_after(MAX_WAIT) as wait:
        async with _turns_of_key[key_id], _turns:
            wait.deadline = float("inf")  # the limit is for waiting, not for the tool
            yield
            return
    raise TimeoutError


async def _count_calls(keys: ConnectionPool, ctx, call_next):
    """Middleware: count and limit tool calls. Connecting and listing tools are free."""
    if ctx.method != "tools/call":
        return await call_next(ctx)
    key_id, name = ctx.request.scope[KEY_ID], (ctx.params or {}).get("name")
    if name not in [tool.name for tool in await mcp_server.mcp.list_tools()]:
        name = "unknown"  # the record never holds what a user wrote
    try:
        call = await _ask(keys, access.start_call, key_id, name)
    except psycopg.Error:
        return mcp_server.refusal("The service is not available now. Try again later.")
    if isinstance(call, access.Refused):
        return mcp_server.refusal(call.message)
    started, chars = time.monotonic(), 0
    try:
        async with _turn(key_id):
            result = await call_next(ctx)
        if isinstance(result, dict):  # else refused for its arguments
            chars = sum(len(part.get("text", "")) for part in result.get("content", ()))
        return result
    except TimeoutError:
        return mcp_server.refusal("The server is busy. Try again in 30 seconds.")
    finally:
        with anyio.CancelScope(shield=True):  # also when the user gives up on the call
            try:
                ms = round((time.monotonic() - started) * 1000)
                await _ask(keys, access.end_call, call, ms, chars)
            except psycopg.Error:
                log.warning("the end of a call was not recorded")


def build_app(keys: ConnectionPool, hosts: tuple[str, ...] = LOCAL):
    """`hosts`: the names this server answers to, with any port."""
    chain = mcp_server.mcp.middleware
    chain.insert(  # before the check of the arguments, so that bad calls count too
        chain.index(mcp_server._strict_arguments), functools.partial(_count_calls, keys)
    )
    app = mcp_server.mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_BODY,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[h for host in hosts for h in (host, f"{host}:*")]
        ),
    )
    app.add_route("/health", _health)
    return KeyCheck(app, keys)


async def _health(request) -> PlainTextResponse:
    """For a check from outside: can the server reach its data?"""

    def ask() -> None:
        with mcp_server._db() as conn:
            conn.execute("SELECT 1")

    try:
        await anyio.to_thread.run_sync(ask, limiter=_threads)
    except Exception:
        return PlainTextResponse("unavailable", 503)
    return PlainTextResponse("ok")


def serve(host: str, port: int) -> None:
    """Fails before serving if a login is unusable."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message).2000s")  # to stderr
    logging.getLogger("mcp").setLevel(logging.ERROR)  # its warnings repeat what users asked
    connect_reader().close()  # says what is wrong; the pool would only time out
    try:
        psycopg.connect(access.gate_conninfo(), connect_timeout=10).close()
    except psycopg.OperationalError:
        raise access.AccessError(
            "cannot open the database of the keys: run `python -m ledgerlens setup-access`"
        ) from None
    get_embedder()
    filings = ConnectionPool(
        reader_conninfo(),
        kwargs=CONNECT,
        configure=prepare,
        max_size=MAX_CALLS + 1,  # one for /health
        **POOL,
    )
    keys = ConnectionPool(
        access.gate_conninfo(),
        kwargs={"connect_timeout": 10, "options": "-c statement_timeout=10000"},
        max_size=5,
        **POOL,
    )
    with filings, keys:
        mcp_server.go_public(filings)
        app = build_app(keys, (*LOCAL, settings.domain) if settings.domain else LOCAL)
        uvicorn.run(
            app,
            host=host,
            port=port,
            access_log=False,
            log_level="warning",
            timeout_graceful_shutdown=10,
        )

"""The MCP server over HTTP, for people who connect from their own AI. Same tools as the local one
(mcp_server.py). Every request stands alone: there are no sessions to keep or to lose."""

import logging

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import ConnectionPool
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse

from ledgerlens import mcp_server
from ledgerlens.embedding import get_embedder
from ledgerlens.reader_role import CONNECT, connect_reader, prepare, reader_conninfo

MAX_BODY = 100_000  # bytes of one request; the longest valid tool call is far smaller
LOCAL = ("127.0.0.1", "localhost")


def build_app(hosts: tuple[str, ...] = LOCAL) -> Starlette:
    """`hosts`: the names this server answers to, with any port."""
    app = mcp_server.mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_BODY,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[h for host in hosts for h in (host, f"{host}:*")]
        ),
    )
    app.add_route("/health", _health)
    return app


async def _health(request) -> PlainTextResponse:
    """For a check from outside: can the server reach its data?"""

    def ask() -> None:
        with mcp_server._db() as conn:
            conn.execute("SELECT 1")

    try:
        await run_in_threadpool(ask)
    except Exception:
        return PlainTextResponse("unavailable", 503)
    return PlainTextResponse("ok")


def serve(port: int) -> None:
    """Run on this machine only. Fails before serving if the reader role is unusable."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message).2000s")  # to stderr
    logging.getLogger("mcp").setLevel(logging.ERROR)  # its warnings repeat what users asked
    connect_reader().close()  # says what is wrong; the pool would only time out
    get_embedder()
    with ConnectionPool(
        reader_conninfo(),
        kwargs=CONNECT,
        configure=prepare,
        check=ConnectionPool.check_connection,
        min_size=1,
        max_size=mcp_server.MAX_CALLS + 1,  # one for /health
        timeout=10,
        # Give up soon and start again with the next call: the waits between tries double, so
        # with the default the service stays down for minutes after the database is back.
        reconnect_timeout=3,
    ) as pool:
        mcp_server.go_public(pool)
        uvicorn.run(build_app(), host="127.0.0.1", port=port, access_log=False, log_level="warning")

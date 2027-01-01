"""What only the server over HTTP does. That every tool works over it is in test_mcp_server.py,
whose session runs on both."""

import asyncio
import json

import httpx
import psycopg
import pytest
from mcp.client import Client

import test_mcp_server as base
from ledgerlens import mcp_server

pytestmark = base.needs_model
reader, world, raw_dir = base.reader, base.world, base.raw_dir
INTERNALS = ("Traceback", "psycopg", "postgres", "password", "python -m", "ledgerlens_rd", "SELECT")


@pytest.fixture(scope="module")
def url(test_url, reader, world, raw_dir):
    with base.http_server(base.server_env(test_url, *reader, RAW_DIR=str(raw_dir))) as address:
        yield address


def post(url, **kwargs):
    headers = {"Accept": "application/json, text/event-stream"} | kwargs.pop("headers", {})
    return httpx.post(f"{url}/mcp", headers=headers, **kwargs)


def call(tool, **arguments):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


def test_simultaneous_calls_are_all_answered_over_few_shared_connections(url, test_url, reader):
    async def many():
        async with Client(f"{url}/mcp") as client:
            calls = [client.call_tool("list_companies", {}) for _ in range(40)]
            return await asyncio.gather(*calls)

    results = asyncio.run(many())
    assert not any(r.is_error for r in results)
    assert len({r.content[0].text for r in results}) == 1
    with psycopg.connect(test_url) as owner:
        (connections,) = owner.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (reader[0],)
        ).fetchone()
    assert 1 <= connections <= mcp_server.MAX_CALLS + 1


def test_a_request_needs_no_session(url):
    answer = post(url, json=call("list_companies"))
    assert answer.status_code == 200 and "mcp-session-id" not in answer.headers
    assert json.loads(answer.json()["result"]["content"][0]["text"])["companies"]
    assert httpx.get(f"{url}/mcp").status_code == 405


def test_other_host_names_web_pages_and_large_requests_are_refused(url):
    ask = call("list_companies")
    assert post(url, json=ask, headers={"Host": "evil.example"}).status_code == 421
    assert post(url, json=ask, headers={"Origin": "https://evil.example"}).status_code == 403
    assert post(url, json=call("search_documents", query="x" * 200_000)).status_code == 413


def test_when_the_data_is_lost_users_see_no_internal_detail(test_url, reader, world, raw_dir):
    role = reader[0]
    env = base.server_env(test_url, *reader, RAW_DIR=str(raw_dir))
    with base.http_server(env) as url, psycopg.connect(test_url, autocommit=True) as owner:
        try:
            owner.execute(f'ALTER ROLE "{role}" NOLOGIN')
            owner.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (role,)
            )
            answer = post(url, json=call("list_companies"), timeout=60).json()["result"]
            health = httpx.get(f"{url}/health", timeout=60)
        finally:
            owner.execute(f'ALTER ROLE "{role}" LOGIN')
        assert answer["isError"] and not [w for w in INTERNALS if w in answer["content"][0]["text"]]
        assert (health.status_code, health.text) == (503, "unavailable")
        # It recovers by itself, within one more call.
        answers = [post(url, json=call("list_companies"), timeout=60).json() for _ in range(2)]
        assert not answers[1]["result"]["isError"]


def test_a_wrong_argument_gives_a_short_message_without_links(url):
    answer = post(url, json=call("get_figures", company="ACME")).json()["result"]
    message = answer["content"][0]["text"]
    assert answer["isError"] and "concept" in message and "http" not in message

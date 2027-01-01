"""What only the server over HTTP does. That every tool works over it is in test_mcp_server.py,
whose session runs on both."""

import asyncio
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import httpx2
import psycopg
import pytest
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

import test_mcp_server as base
from ledgerlens import http_server

pytestmark = base.needs_model
reader, world, raw_dir, gate = base.reader, base.world, base.raw_dir, base.gate
INTERNALS = ("Traceback", "psycopg", "postgres", "password", "python -m", "ledgerlens_rd", "SELECT")


@pytest.fixture(scope="module")
def env(test_url, reader, world, raw_dir, gate):
    return base.server_env(test_url, *reader, RAW_DIR=str(raw_dir), **gate)


@pytest.fixture(scope="module")
def url(env):
    with base.http_server(env) as address:
        yield address


@pytest.fixture
def key(env):
    return base.new_key(env)


def post(url, key=None, **kwargs):
    headers = {"Accept": "application/json, text/event-stream"} | kwargs.pop("headers", {})
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return httpx.post(f"{url}/mcp", headers=headers, timeout=60, **kwargs)


def call(tool, **arguments):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


def test_simultaneous_calls_are_all_answered_over_few_shared_connections(
    url, key, test_url, reader
):
    async def many():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=60)
        async with Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
            calls = [client.call_tool("list_companies", {}) for _ in range(40)]
            return await asyncio.gather(*calls)

    results = asyncio.run(many())
    assert not any(r.is_error for r in results)
    assert len({r.content[0].text for r in results}) == 1
    with psycopg.connect(test_url) as owner:
        (connections,) = owner.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE usename = %s", (reader[0],)
        ).fetchone()
    assert 1 <= connections <= http_server.MAX_CALLS + 1


def test_a_request_needs_no_session(url, key):
    answer = post(url, key, json=call("list_companies"))
    assert answer.status_code == 200 and "mcp-session-id" not in answer.headers
    assert json.loads(answer.json()["result"]["content"][0]["text"])["companies"]
    assert httpx.get(f"{url}/mcp", headers={"Authorization": f"Bearer {key}"}).status_code == 405


def test_other_host_names_web_pages_and_large_requests_are_refused(url, key):
    ask = call("list_companies")
    assert post(url, key, json=ask, headers={"Host": "evil.example"}).status_code == 421
    assert post(url, key, json=ask, headers={"Origin": "https://evil.example"}).status_code == 403
    assert post(url, key, json=call("search_documents", query="x" * 200_000)).status_code == 413


def test_when_the_data_is_lost_users_see_no_internal_detail(test_url, reader, env, key):
    role = reader[0]
    with base.http_server(env) as url, psycopg.connect(test_url, autocommit=True) as owner:
        try:
            owner.execute(f'ALTER ROLE "{role}" NOLOGIN')
            owner.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (role,)
            )
            answer = post(url, key, json=call("list_companies")).json()["result"]
            health = httpx.get(f"{url}/health", timeout=60)
        finally:
            owner.execute(f'ALTER ROLE "{role}" LOGIN')
        assert answer["isError"] and not [w for w in INTERNALS if w in answer["content"][0]["text"]]
        assert (health.status_code, health.text) == (503, "unavailable")
        # It recovers by itself, within one more call.
        answers = [post(url, key, json=call("list_companies")).json() for _ in range(2)]
        assert not answers[1]["result"]["isError"]


def test_a_wrong_argument_gives_a_short_message_without_links(url, key):
    answer = post(url, key, json=call("get_figures", company="ACME")).json()["result"]
    message = answer["content"][0]["text"]
    assert answer["isError"] and "concept" in message and "http" not in message


# --- keys and limits ------------------------------------------------------------------------


def rows(env, query):
    with psycopg.connect(owner_of_keys(env)) as c:
        return c.execute(query).fetchall()


def owner_of_keys(env):
    return psycopg.conninfo.make_conninfo(env["DATABASE_URL"], dbname=access_name(env))


def access_name(env):
    return psycopg.conninfo.conninfo_to_dict(env["DATABASE_URL"])["dbname"] + "_access"


def test_without_an_active_key_nothing_is_answered(url, env):
    for headers in (
        {},
        {"Authorization": "Bearer ll_wrong"},
        {"Authorization": "Bearer"},
        {"Authorization": "Basic ll_x"},
    ):
        for body in (call("list_companies"), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}):
            answer = post(url, headers=headers, json=body)
            assert answer.status_code == 401 and "valid key" in answer.json()["error"]
    key = base.new_key(env)
    in_address = httpx.post(f"{url}/mcp?key={key}&token={key}", json=call("list_companies"))
    assert in_address.status_code == 401


def test_a_revoked_key_stops_on_the_next_request_and_the_name_can_get_a_new_one(url, env):
    key = base.new_key(env, "Ana Ruiz")
    assert post(url, key, json=call("list_companies")).status_code == 200
    again = base.run_cli(["keys", "create", "Ana Ruiz"], env)
    assert again.returncode == 2 and "already has a key" in again.stderr
    assert base.run_cli(["keys", "revoke", "Ana Ruiz"], env).returncode == 0
    assert post(url, key, json=call("list_companies")).status_code == 401
    assert base.run_cli(["keys", "revoke", "Ana Ruiz"], env).returncode == 2
    new = base.new_key(env, "Ana Ruiz")
    assert post(url, new, json=call("list_companies")).status_code == 200
    listed = base.run_cli(["keys", "list"], env).stdout
    assert listed.count("Ana Ruiz: ") == 2 and "1 calls in the last 24 hours" in listed
    assert key not in listed and new not in listed


def test_simultaneous_calls_cannot_pass_the_limit_and_the_answer_says_when_to_return(url, env):
    key, other = base.new_key(env, "busy"), base.new_key(env)
    for _ in range(3):  # free: connecting and listing tools
        post(url, key, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    with ThreadPoolExecutor(20) as threads:
        ask = [
            threads.submit(post, url, key, json=call("list_concepts", company="ACME"))
            for _ in range(75)
        ]
        results = [a.result().json()["result"] for a in ask]
    refused = [r["content"][0]["text"] for r in results if r.get("isError")]
    assert len(refused) == 15
    for message in refused:
        wait = re.fullmatch(
            r"Limit reached: 60 calls a minute\. Try again in (\d+) seconds\.", message
        )
        assert 1 <= int(wait[1]) <= 60
    assert not post(url, other, json=call("list_companies")).json()["result"].get("isError")
    (count,) = rows(
        env, "SELECT count(*) FROM usage u JOIN keys k ON k.id = u.key_id WHERE k.name = 'busy'"
    )[0]
    assert count == 60


def test_one_person_cannot_keep_the_others_waiting(url, env, test_url):
    heavy, other = base.new_key(env), base.new_key(env)
    ask = {"url": url, "json": call("list_concepts", company="ACME")}
    with psycopg.connect(test_url) as owner, ThreadPoolExecutor(50) as threads:
        owner.execute("LOCK TABLE figures")  # the calls of `heavy` wait for this
        waiting = [threads.submit(post, key=heavy, **ask) for _ in range(50)]
        time.sleep(1)
        started = time.monotonic()
        answer = post(url, other, json=call("list_filings", company="ACME")).json()["result"]
        assert not answer.get("isError") and time.monotonic() - started < 2
        owner.rollback()
        results = [w.result().json()["result"] for w in waiting]
    assert not [r for r in results if r.get("isError")]


def test_a_tool_name_that_is_not_text_is_counted_and_refused(url, env):
    key = base.new_key(env, "odd")
    body = call("x") | {"params": {"name": ["list_companies"], "arguments": {}}}
    answer = post(url, key, json=body)
    assert "error" in answer.json() and "Traceback" not in answer.text
    assert post(url, key, json=call("list_companies")).status_code == 200


def test_listeners_which_would_stay_open_are_not_offered(url, key):
    async def listen():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=10)
        async with Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
            async with client.listen(tools_list_changed=True):
                pass

    with pytest.raises(BaseException) as caught:  # noqa: B017
        asyncio.run(listen())
    assert "not found" in repr(caught.value).lower() or "not support" in repr(caught.value).lower()


def test_the_daily_limit(url, env):
    key = base.new_key(env, "daily")
    with psycopg.connect(owner_of_keys(env)) as c:
        c.execute(
            "INSERT INTO usage (key_id, tool, at) SELECT k.id, 'x', now() - interval '23 hours' "
            "FROM keys k, generate_series(1, 2000) WHERE k.name = 'daily'"
        )
    answer = post(url, key, json=call("list_companies")).json()["result"]
    message = answer["content"][0]["text"]
    found = re.search(r"2000 calls a day\. Try again in (\d+) seconds", message)
    assert answer["isError"] and 3500 < int(found[1]) <= 3600


def test_the_record_has_the_use_but_never_the_key_or_the_question(url, env):
    key = base.new_key(env, "recorded")
    post(url, key, json=call("search_documents", query="zebra motors question"))
    post(url, key, json=call("secret-question-as-a-tool-name"))
    post(url, key, json=call("list_companies", wrong="zebra"))
    found = rows(
        env,
        "SELECT u.tool, u.at IS NOT NULL, u.ms >= 0, u.chars FROM usage u "
        "JOIN keys k ON k.id = u.key_id WHERE k.name = 'recorded' ORDER BY u.id",
    )
    assert [r[0] for r in found] == ["search_documents", "unknown", "list_companies"]
    assert all(r[1] and r[2] for r in found) and found[0][3] > 100
    everything = str(rows(env, "SELECT k::text FROM keys k UNION ALL SELECT u::text FROM usage u"))
    assert key not in everything and "zebra" not in everything and "secret" not in everything


def test_the_login_that_checks_keys_cannot_touch_filings_or_change_keys(env, gate):
    login = (gate["LEDGERLENS_GATE_ROLE"], gate["LEDGERLENS_GATE_PASSWORD"])

    def refused(dbname, statement):
        conninfo = psycopg.conninfo.make_conninfo(
            env["DATABASE_URL"], user=login[0], password=login[1], dbname=dbname
        )
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            psycopg.connect(conninfo, autocommit=True) as c,
        ):
            c.execute(statement)

    filings = psycopg.conninfo.conninfo_to_dict(env["DATABASE_URL"])["dbname"]
    with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
        psycopg.connect(
            env["DATABASE_URL"], user=login[0], password=login[1], dbname=filings
        )
    for statement in (
        "INSERT INTO keys (name, sha256) VALUES ('x', 'y')",
        "UPDATE keys SET revoked_at = NULL",
        "DELETE FROM usage",
        "UPDATE usage SET at = now() - interval '9 days'",
        "CREATE TABLE t (x int)",
    ):
        refused(access_name(env), statement)
    reader_conninfo = psycopg.conninfo.make_conninfo(
        env["DATABASE_URL"],
        user=env["LEDGERLENS_READER_ROLE"],
        password=env["LEDGERLENS_READER_PASSWORD"],
        dbname=access_name(env),
    )
    with pytest.raises(psycopg.OperationalError):  # nor the reader the keys
        psycopg.connect(reader_conninfo)


def test_the_server_does_not_start_without_its_database_of_keys(env):
    done = base.run_cli(["serve"], env | {"LEDGERLENS_GATE_PASSWORD": "wrong"})
    assert done.returncode == 2 and "setup-access" in done.stderr and "wrong" not in done.stderr
    done = base.run_cli(["serve"], env | {"LEDGERLENS_GATE_PASSWORD": ""})
    assert done.returncode == 2 and "Traceback" not in done.stderr


def test_setup_prepares_everything_and_keeps_the_keys(env, url):
    key = base.new_key(env)
    done = base.run_cli(["setup"], env)
    assert done.returncode == 0, done.stderr
    assert post(url, key, json=call("list_companies")).status_code == 200


def test_the_server_answers_to_its_public_name(env, key):
    with base.http_server(env | {"LEDGERLENS_DOMAIN": "data.example"}) as url:
        ask = {"key": key, "json": call("list_companies")}
        assert post(url, headers={"Host": "data.example"}, **ask).status_code == 200
        assert post(url, headers={"Host": "other.example"}, **ask).status_code == 421

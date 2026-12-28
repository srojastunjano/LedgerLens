import json
import os
import time

import httpx
import psycopg
import pytest
from starlette.testclient import TestClient

from ledgerlens import web
from ledgerlens.__main__ import main
from ledgerlens.db import connect
from ledgerlens.watchlist import add_company, list_watched
from test_edgar_finder import FakeEdgar, status_error

EXCHANGES = {
    "fields": ["cik", "name", "ticker", "exchange"],
    "data": [
        [200406, "JOHNSON & JOHNSON", "JNJ", "NYSE"],
        [9999990, "FOREIGN FILER HOLDINGS LTD", "FRGN", "OTC"],
    ],
}


class Edgar(FakeEdgar):
    def __init__(self):
        super().__init__(answers={web.EXCHANGES_URL: json.dumps(EXCHANGES).encode()})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


@pytest.fixture
def site(conn, test_url, monkeypatch, tmp_path):
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setattr(web, "LOCK", tmp_path / ".update.lock")
    monkeypatch.setattr(web, "connect", lambda: connect(test_url))
    monkeypatch.setattr(web, "EdgarClient", Edgar)
    monkeypatch.setattr(web, "updater", web.Updater())
    monkeypatch.setattr(web, "UPDATE_COMMAND", ["/bin/echo", "all done"])
    yield TestClient(web.app, base_url="http://127.0.0.1:8082")
    conn.rollback()
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM entities")
    conn.commit()


def post(site, ticker="JNJ", exchange="NYSE"):
    return site.post("/api/companies", json={"ticker": ticker, "exchange": exchange})


def finished(site):
    for _ in range(200):
        update = site.get("/api/status").json()["update"]
        if not update["running"]:
            return update
        time.sleep(0.02)
    raise AssertionError("the update did not finish")


def test_page_is_served(site):
    assert "Ticker symbol" in site.get("/").text


def test_the_web_command_serves_this_machine_only(monkeypatch):
    served = {}
    monkeypatch.setattr(web.uvicorn, "run", lambda app, **kw: served.update(kw, app=app))
    assert main(["web"]) == 0
    assert (served["app"], served["host"], served["port"]) == (web.app, "127.0.0.1", 8082)


def test_adding_a_company_stores_it_and_runs_the_update(site):
    response = post(site, " jnj ")
    assert response.status_code == 200
    assert response.json() == {"name": "JOHNSON & JOHNSON", "warning": None, "started": True}
    assert finished(site) == {"running": False, "exit_code": 0, "lines": ["all done"]}
    (company,) = site.get("/api/status").json()["companies"]
    assert (company["ticker"], company["documents"], company["waiting"]) == ("JNJ", 0, 0)


@pytest.mark.parametrize(
    "ticker, exchange, message",
    [
        ("JNJ", "Nasdaq", "on NYSE, not on Nasdaq"),
        ("NOPE", "NYSE", "No SEC company"),
        ("SHEL", "LSE", "not supported yet"),
        ("  ", "NYSE", "Write a ticker"),
        (5, "NYSE", "Send a ticker"),
    ],
)
def test_refusals_store_nothing_and_run_nothing(site, conn, ticker, exchange, message):
    response = post(site, ticker, exchange)
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert list_watched(conn) == []
    assert web.updater.exit_code is None and not web.updater.running


def test_a_company_with_foreign_forms_is_added_with_a_warning(site, monkeypatch):
    assert "not collected" in post(site, "FRGN", "OTC").json()["warning"]
    finished(site)


def test_no_company_is_added_while_an_update_runs(site, conn):
    web.updater.running = True
    assert post(site).status_code == 409
    assert list_watched(conn) == []


def test_a_failed_or_missing_update_command_is_reported(site, monkeypatch):
    monkeypatch.setattr(web, "UPDATE_COMMAND", ["/usr/bin/false"])
    post(site)
    assert finished(site)["exit_code"] == 1
    monkeypatch.setattr(web, "UPDATE_COMMAND", ["/no/such/file"])
    post(site)
    assert "could not start" in finished(site)["lines"][0]


def test_each_update_shows_its_own_output_and_errors_only(site, monkeypatch):
    monkeypatch.setattr(web, "UPDATE_COMMAND", ["/bin/sh", "-c", "echo out; echo err >&2"])
    for _ in range(2):
        assert web.updater.start()
        assert finished(site)["lines"] == ["out", "err"]


def test_sec_and_database_failures_are_plain_messages(site, monkeypatch):
    def down(*args):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(Edgar, "get", down)
    assert post(site).status_code == 502

    def blocking(self, url):
        raise status_error(url, 429)

    monkeypatch.setattr(Edgar, "get", blocking)
    response = post(site)
    assert response.status_code == 502 and "blocked by SEC" in response.json()["error"]

    def no_database():
        raise psycopg.OperationalError("password=secret")

    monkeypatch.setattr(web, "connect", no_database)
    response = site.get("/api/status")
    assert response.status_code == 503 and "secret" not in response.text


def test_other_websites_cannot_use_it(site, conn):
    body = json.dumps({"ticker": "JNJ", "exchange": "NYSE"})
    sent = site.post("/api/companies", content=body, headers={"content-type": "text/plain"})
    assert sent.status_code == 415
    assert site.get("/", headers={"host": "evil.example"}).status_code == 400
    assert list_watched(conn) == []


TABLES = (
    "entities",
    "entity_identifiers",
    "watchlist",
    "documents",
    "blocks",
    "figures",
    "insider_trades",
    "passages",
    "quarantine",
)


def stored(conn, name, files):
    """A company with one document per file and rows in every table. Returns its id."""
    (entity,) = conn.execute(
        "INSERT INTO entities (kind, name, country) VALUES ('company', %s, 'US') RETURNING id",
        (name,),
    ).fetchone()
    conn.execute(
        "INSERT INTO entity_identifiers (entity_id, scheme, value) VALUES (%s, 'ticker', %s)",
        (entity, name),
    )
    conn.execute("INSERT INTO watchlist (entity_id) VALUES (%s)", (entity,))
    for file in files:
        path = web.settings.raw_dir / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
        (doc,) = conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at, storage_path, status) "
            "VALUES (%s, 'edgar', %s, 'r', '10-K', 'u', now(), %s, 'parsed') RETURNING id",
            (entity, file, file),
        ).fetchone()
        (block,) = conn.execute(
            "INSERT INTO blocks (document_id, seq, kind, text, anchor) "
            "VALUES (%s, 1, 'paragraph', 't', '#a') RETURNING id",
            (doc,),
        ).fetchone()
        conn.execute(
            "INSERT INTO figures (entity_id, block_id, concept, value, unit, period_end, method) "
            "VALUES (%s, %s, 'Revenues', 1, 'USD', '2026-01-01', 'xbrl')",
            (entity, block),
        )
        conn.execute(
            "INSERT INTO insider_trades (entity_id, block_id, issuer_cik, issuer_name, "
            "insider_name, insider_cik, is_derivative, is_holding) "
            "VALUES (%s, %s, '0000000001', 'i', 'n', '0000000002', false, false)",
            (entity, block),
        )
        conn.execute(
            "INSERT INTO passages (block_id, seq, text, context, embedding, embedding_model) "
            "VALUES (%s, 1, 't', 'c', %s::vector, 'm')",
            (block, str([1] * 384)),
        )
        conn.execute(
            "INSERT INTO quarantine (document_id, block_id, stage, reason) "
            "VALUES (%s, %s, 's', 'r')",
            (doc, block),
        )
    conn.commit()
    return entity


def add_document(conn, entity, name, status, indexed=False):
    """A document with no file of its own."""
    conn.execute(
        "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
        "published_at, status, indexed_at) VALUES (%s, 'edgar', %s, 'r', '10-K', 'u', now(), %s, "
        "CASE WHEN %s THEN now() END)",
        (entity, name, status, indexed),
    )
    conn.commit()


def counts(conn):
    found = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
    conn.rollback()
    return found


def test_delete_removes_everything_of_that_company_only(site, conn):
    stored(conn, "KEEP", ["aa/shared.htm", "bb/keep.htm"])
    before = counts(conn)
    assert all(before.values())
    gone = stored(conn, "GONE", ["aa/shared.htm", "cc/gone.htm"])
    add_document(conn, gone, "not downloaded yet", "queued")
    response = site.delete(f"/api/companies/{gone}")
    assert response.json() == {"name": "GONE", "space_freed": True}
    assert counts(conn) == before
    raw = web.settings.raw_dir
    left = sorted(p.relative_to(raw).as_posix() for p in raw.rglob("*.htm"))
    assert left == ["aa/shared.htm", "bb/keep.htm"]
    assert not web.LOCK.is_symlink()
    assert site.delete(f"/api/companies/{gone}").status_code == 404


def test_waiting_counts_what_is_still_to_download_read_or_index(site, conn):
    entity = stored(conn, "WAIT", [])
    for status in ("queued", "downloaded", "parsed", "failed"):
        add_document(conn, entity, status, status)
    add_document(conn, entity, "done", "parsed", indexed=True)
    (company,) = site.get("/api/status").json()["companies"]
    assert (company["documents"], company["waiting"]) == (5, 3)


def test_a_delete_says_when_the_space_was_not_freed(site, conn, monkeypatch):
    entity = stored(conn, "GONE", ["cc/gone.htm"])
    real = web.connect

    def no_second_connection():
        raise psycopg.OperationalError("gone")

    def connect_once():
        monkeypatch.setattr(web, "connect", no_second_connection)
        return real()

    monkeypatch.setattr(web, "connect", connect_once)
    response = site.delete(f"/api/companies/{entity}")
    assert response.json() == {"name": "GONE", "space_freed": False}


def test_a_lock_taken_between_the_check_and_the_create_is_respected(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "LOCK", tmp_path / ".update.lock")

    def another_takes_it(pid):  # asked for after the check, before the lock is created
        web.LOCK.symlink_to("1|theirs")
        return "now"

    monkeypatch.setattr(web, "_started", another_takes_it)
    with pytest.raises(web.UpdateRunning), web.update_lock():
        pass
    assert os.readlink(web.LOCK) == "1|theirs"


def test_delete_is_refused_during_an_update_but_not_after_a_crashed_one(site, conn):
    entity = stored(conn, "GONE", ["cc/gone.htm"])
    web.updater.running = True
    assert site.delete(f"/api/companies/{entity}").status_code == 409
    web.updater.running = False
    pid = os.getpid()
    web.LOCK.symlink_to(f"{pid}|{web._started(str(pid))}")  # an update started elsewhere
    assert site.delete(f"/api/companies/{entity}").status_code == 409
    assert counts(conn)["documents"] == 1 and web.LOCK.is_symlink()
    web.LOCK.unlink()
    web.LOCK.symlink_to(f"{pid}|another time")
    assert site.delete(f"/api/companies/{entity}").status_code == 200


def test_a_delete_clears_the_finished_update_but_a_refused_one_does_not(site, conn):
    entity = stored(conn, "GONE", ["cc/gone.htm"])
    web.updater.exit_code, web.updater.lines = 0, ["an earlier update"]
    assert site.delete("/api/companies/999999").status_code == 404
    web.LOCK.symlink_to(f"{os.getpid()}|{web._started(str(os.getpid()))}")  # an update elsewhere
    assert site.delete(f"/api/companies/{entity}").status_code == 409
    web.LOCK.unlink()
    assert site.get("/api/status").json()["update"]["lines"] == ["an earlier update"]
    assert site.delete(f"/api/companies/{entity}").status_code == 200
    assert site.get("/api/status").json()["update"] == {
        "running": False,
        "exit_code": None,
        "lines": [],
    }


def test_the_limit_says_what_to_do_on_the_page(site, conn):
    for i in range(web.watchlist.MAX_ACTIVE):
        stored(conn, f"T{i}", [])
    response = post(site)
    assert response.status_code == 400
    assert response.json() == {
        "error": f"You already follow {web.watchlist.MAX_ACTIVE} companies, the maximum. "
        "Delete one first."
    }
    assert "watch remove" not in response.text
    assert web.updater.exit_code is None and not web.updater.running
    with pytest.raises(ValueError, match="Remove one with `watch remove TICKER` first."):
        add_company(conn, Edgar(), "JNJ")

import json
from datetime import date
from types import SimpleNamespace

import httpx
import psycopg
import pytest

from ledgerlens import __main__ as cli
from ledgerlens import watchlist
from ledgerlens.edgar.client import EdgarClient
from ledgerlens.edgar.finder import Blocked
from ledgerlens.watchlist import MAX_ACTIVE, add_company, discover, list_watched, remove_company
from test_edgar_finder import (
    BLOCK_PAGE,
    FIXTURES,
    FRGN,
    INDEX_8K,
    INDEX_10KT,
    JNJ,
    NOT_AN_INDEX,
    FakeEdgar,
    index_page,
)


@pytest.fixture(autouse=True)
def fixed_cutoff(monkeypatch):
    monkeypatch.setattr(watchlist, "_cutoff", lambda years: date(2026, 1, 1))


@pytest.fixture(autouse=True)
def isolated(conn, tmp_path, monkeypatch):
    """discover commits after each company, so what a test leaves is removed afterwards."""
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "data" / "raw"))  # the clients' rate-limit file
    yield
    conn.rollback()
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM entities")  # identifiers and watchlist go with them
    conn.commit()


def active_count(conn):
    return conn.execute("SELECT count(*) FROM watchlist WHERE active").fetchone()[0]


def fill(conn, n, kind="company"):
    for i in range(n):
        (entity_id,) = conn.execute(
            "INSERT INTO entities (kind, name, country) VALUES (%s, %s, 'US') RETURNING id",
            (kind, f"Filler {kind} {i}"),
        ).fetchone()
        conn.execute("INSERT INTO watchlist (entity_id) VALUES (%s)", (entity_id,))


def docs(conn, name_like):
    return conn.execute(
        "SELECT d.doc_type, d.source_doc_id FROM documents d JOIN entities e ON e.id = d.entity_id "
        "WHERE e.name ILIKE %s ORDER BY d.id",
        (name_like,),
    ).fetchall()


def test_add_stores_entity_and_identifiers(conn):
    entity_id, name, _ = add_company(conn, FakeEdgar(), "jnj")
    assert name == "JOHNSON & JOHNSON"
    assert conn.execute(
        "SELECT kind, name, country FROM entities WHERE id = %s", (entity_id,)
    ).fetchone() == ("company", "JOHNSON & JOHNSON", "US")
    assert conn.execute(
        "SELECT scheme, value FROM entity_identifiers WHERE entity_id = %s ORDER BY scheme",
        (entity_id,),
    ).fetchall() == [("cik", "0000200406"), ("ticker", "JNJ")]
    assert list_watched(conn) == [("JNJ", "JOHNSON & JOHNSON", 5, True)]


def test_add_with_years_and_unknown_ticker(conn):
    add_company(conn, FakeEdgar(), "JNJ", years=2)
    assert list_watched(conn)[0][2] == 2
    with pytest.raises(ValueError, match="NOPE"):
        add_company(conn, FakeEdgar(), "NOPE")


def test_second_ticker_of_the_same_company_reuses_the_entity(conn):
    first, *_ = add_company(conn, FakeEdgar(), "GOOGL")
    second, *_ = add_company(conn, FakeEdgar(), "GOOG")
    assert first == second
    assert conn.execute("SELECT count(*) FROM entities").fetchone()[0] == 1


def test_remove_deactivates_and_readding_reactivates(conn):
    entity_id, *_ = add_company(conn, FakeEdgar(), "JNJ", years=3)
    assert remove_company(conn, "jnj") == "JOHNSON & JOHNSON"
    assert list_watched(conn) == [("JNJ", "JOHNSON & JOHNSON", 3, False)]
    again, *_ = add_company(conn, FakeEdgar(), "JNJ")
    assert again == entity_id
    assert list_watched(conn) == [("JNJ", "JOHNSON & JOHNSON", 3, True)]
    with pytest.raises(ValueError, match="XYZ"):
        remove_company(conn, "XYZ")


def test_limit_of_25_active_counts_companies_and_funds(conn):
    fill(conn, 24)
    fill(conn, 1, kind="fund")
    assert active_count(conn) == MAX_ACTIVE
    with pytest.raises(ValueError, match="25 active"):
        add_company(conn, FakeEdgar(), "JNJ")


def test_limit_frees_up_on_remove_and_applies_to_reactivation(conn):
    add_company(conn, FakeEdgar(), "JNJ")
    fill(conn, MAX_ACTIVE - 1)
    add_company(conn, FakeEdgar(), "JNJ")  # already active: not a new entry, no error
    remove_company(conn, "JNJ")
    fill(conn, 1)
    with pytest.raises(ValueError, match="25 active"):
        add_company(conn, FakeEdgar(), "JNJ")  # reactivation would make 26
    conn.execute(
        "UPDATE watchlist SET active = false "
        "WHERE entity_id IN (SELECT entity_id FROM watchlist WHERE active LIMIT 1)"
    )
    add_company(conn, FakeEdgar(), "JNJ")
    assert active_count(conn) == MAX_ACTIVE


def test_discover_queues_each_file_once(conn):
    add_company(conn, FakeEdgar(), "JNJ")
    add_company(conn, FakeEdgar(), "SPCX")
    client = FakeEdgar()
    assert discover(conn, client) == (10, {}, [])
    assert [t for t, _ in docs(conn, "JOHNSON%")].count("EX-99.1") == 1
    assert sorted(t for t, _ in docs(conn, "SPACE%")) == ["4", "4/A", "424B4", "S-1"]
    assert conn.execute("SELECT DISTINCT status FROM documents").fetchall() == [("queued",)]

    again = FakeEdgar()
    assert discover(conn, again) == (0, {}, [])
    assert INDEX_8K not in again.requested  # a known 8-K's index page is not read again
    assert conn.execute("SELECT count(*) FROM documents").fetchone()[0] == 10


WITH_EX13 = {INDEX_10KT: index_page(("10-KT", "/a/main.htm"), ("EX-13", "/a/annual.htm"))}


def test_the_ex13_is_queued_when_a_company_is_added(conn):
    add_company(conn, FakeEdgar(), "FRGN")
    discover(conn, FakeEdgar(answers=WITH_EX13))
    assert [t for t, _ in docs(conn, "%")] == ["10-KT", "EX-13"]


def test_the_ex13_is_queued_when_a_watched_company_releases_it(conn):
    before = json.loads((FIXTURES / "frgn_submissions.json").read_text())
    recent = before["filings"]["recent"]
    keep = [i for i, form in enumerate(recent["form"]) if form != "10-KT"]
    before["filings"]["recent"] = {k: [v[i] for i in keep] for k, v in recent.items()}
    add_company(conn, FakeEdgar(), "FRGN")
    discover(conn, FakeEdgar(answers={FRGN: json.dumps(before).encode()}))
    assert docs(conn, "%") == []

    assert discover(conn, FakeEdgar(answers=WITH_EX13))[0] == 2
    assert [t for t, _ in docs(conn, "%")] == ["10-KT", "EX-13"]
    assert discover(conn, FakeEdgar(answers=WITH_EX13))[0] == 0


def test_discover_does_not_duplicate_files_already_queued(conn):
    add_company(conn, FakeEdgar(), "SPCX")
    discover(conn, FakeEdgar())
    conn.execute("DELETE FROM documents WHERE doc_type = '424B4'")
    # the deleted filing is unknown again; the files that exist already are not added twice
    assert discover(conn, FakeEdgar()) == (1, {}, [])


def test_inactive_entries_are_not_discovered(conn):
    add_company(conn, FakeEdgar(), "SPCX")
    remove_company(conn, "SPCX")
    assert discover(conn, FakeEdgar()) == (0, {}, [])


def test_doc_types_override_is_used(conn):
    entity_id, *_ = add_company(conn, FakeEdgar(), "SPCX")
    conn.execute(
        "UPDATE watchlist SET doc_types = ARRAY['S-1/A'] WHERE entity_id = %s", (entity_id,)
    )
    assert discover(conn, FakeEdgar()) == (2, {}, [])


def test_one_failing_company_does_not_stop_the_others(conn):
    add_company(conn, FakeEdgar(), "JNJ")
    add_company(conn, FakeEdgar(), "SPCX")
    new, failures, _ = discover(conn, FakeEdgar(fail={JNJ: httpx.ConnectError("down")}))
    assert new == 4
    assert list(failures) == ["JOHNSON & JOHNSON"]
    assert "ConnectError" in failures["JOHNSON & JOHNSON"]
    assert docs(conn, "JOHNSON%") == []


def status_error(url, status):
    return httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", url), response=httpx.Response(status)
    )


def test_each_company_is_committed_when_it_is_done(conn):
    add_company(conn, FakeEdgar(), "SPCX")
    add_company(conn, FakeEdgar(), "JNJ")
    conn.commit()
    # the run is interrupted while the second company is being read
    with pytest.raises(KeyboardInterrupt):
        discover(conn, FakeEdgar(fail={JNJ: KeyboardInterrupt()}))
    conn.rollback()  # as when the process dies: nothing uncommitted survives
    assert len(docs(conn, "SPACE%")) == 4
    assert docs(conn, "JOHNSON%") == []


def test_a_filing_is_never_queued_half(conn):
    add_company(conn, FakeEdgar(), "JNJ")
    # the connection fails on the 8-K's index page: nothing of that company is stored
    new, failures, _ = discover(conn, FakeEdgar(fail={INDEX_8K: httpx.ConnectError("down")}))
    assert new == 0 and len(failures) == 1
    assert docs(conn, "JOHNSON%") == []
    # the next run succeeds and stores the whole filing
    assert discover(conn, FakeEdgar()) == (6, {}, [])


def test_a_missing_index_page_fails_only_its_filing_and_is_retried(conn):
    add_company(conn, FakeEdgar(), "JNJ")
    new, failures, _ = discover(conn, FakeEdgar(fail={INDEX_8K: status_error(INDEX_8K, 404)}))
    assert new == 3  # the company's other filings are queued
    assert failures == {"JOHNSON & JOHNSON filing 0000200406-26-000189": "index page: HTTP 404"}
    assert "8-K" not in [t for t, _ in docs(conn, "JOHNSON%")]  # nothing of that filing, no part
    assert not any(t.startswith("EX-99") for t, _ in docs(conn, "JOHNSON%"))
    # the next run tries it again
    assert discover(conn, FakeEdgar()) == (3, {}, [])
    assert len(docs(conn, "JOHNSON%")) == 6


@pytest.mark.parametrize("status", [403, 429])
def test_blocking_stops_the_run_and_keeps_what_was_found(conn, status):
    add_company(conn, FakeEdgar(), "SPCX")
    add_company(conn, FakeEdgar(), "JNJ")
    add_company(conn, FakeEdgar(), "FRGN")
    client = FakeEdgar(fail={INDEX_8K: status_error(INDEX_8K, status)})
    new, failures, _ = discover(conn, client)
    assert len(docs(conn, "SPACE%")) == 4  # the company before the block is kept
    assert new == 4 + len(docs(conn, "JOHNSON%"))  # and so are complete filings of the blocked one
    assert list(failures) == ["JOHNSON & JOHNSON"]
    assert (
        f"HTTP {status}" in failures["JOHNSON & JOHNSON"]
        and "stopped" in failures["JOHNSON & JOHNSON"]
    )
    assert FRGN not in client.requested  # the run stopped at once
    assert docs(conn, "FOREIGN%") == []


def test_a_reused_ticker_moves_to_its_new_company(conn):
    old = conn.execute(
        "INSERT INTO entities (kind, name, country) VALUES ('company', 'Old Co', 'US') RETURNING id"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO entity_identifiers (entity_id, scheme, value) VALUES "
        "(%s, 'cik', '0000000001'), (%s, 'ticker', 'JNJ')",
        (old, old),
    )
    conn.execute("INSERT INTO watchlist (entity_id) VALUES (%s)", (old,))
    new, *_ = add_company(conn, FakeEdgar(), "JNJ")
    assert new != old
    assert conn.execute(
        "SELECT entity_id FROM entity_identifiers WHERE scheme = 'ticker' AND value = 'JNJ'"
    ).fetchall() == [(new,)]
    assert remove_company(conn, "JNJ") == "JOHNSON & JOHNSON"
    assert conn.execute("SELECT active FROM watchlist WHERE entity_id = %s", (old,)).fetchone() == (
        True,
    )


class TwoCompaniesOneFiling(FakeEdgar):
    """Company 2 is listed on the same filings as SPCX."""

    def get(self, url):
        return super().get(url.replace("CIK0000000002", "CIK0001181412"))


def test_a_filing_listed_under_two_companies_is_stored_for_both(conn):
    first, *_ = add_company(conn, FakeEdgar(), "SPCX")
    second = conn.execute(
        "INSERT INTO entities (kind, name, country) VALUES ('company', 'Partner', 'US') "
        "RETURNING id"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO entity_identifiers (entity_id, scheme, value) "
        "VALUES (%s, 'cik', '0000000002')",
        (second,),
    )
    conn.execute("INSERT INTO watchlist (entity_id) VALUES (%s)", (second,))
    assert discover(conn, TwoCompaniesOneFiling()) == (8, {}, [])
    for entity_id in (first, second):
        assert conn.execute(
            "SELECT count(*) FROM documents WHERE entity_id = %s", (entity_id,)
        ).fetchone() == (4,)
    # nothing is looked up again for either of them
    again = TwoCompaniesOneFiling()
    assert discover(conn, again) == (0, {}, [])
    # one entity cannot hold the same file twice
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at) SELECT entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at FROM documents WHERE entity_id = %s LIMIT 1",
            (first,),
        )


def test_unsupported_forms_give_a_warning_on_add_and_on_discover(conn):
    _, _, warning = add_company(conn, FakeEdgar(), "FRGN")
    assert warning == "3 filings skipped (1 20-F, 2 6-K): these forms are not collected"
    assert add_company(conn, FakeEdgar(), "JNJ")[2] is None
    new, failures, warnings = discover(conn, FakeEdgar())
    assert (new, failures) == (7, {})  # 10-KT of FRGN, JNJ's 6
    assert warnings == [f"FOREIGN FILER HOLDINGS LTD: {warning}"]


def test_add_asks_sec_once_more_for_the_warning(conn):
    client = FakeEdgar()
    add_company(conn, client, "FRGN")
    assert client.requested == [
        "https://www.sec.gov/files/company_tickers.json",
        FRGN,
    ]


def real_client(monkeypatch, error):
    def handler(request):
        raise error

    monkeypatch.setenv("SEC_USER_AGENT", "SecretAgent secret@example.invalid")
    return EdgarClient(transport=httpx.MockTransport(handler))


def test_discover_reports_a_connection_error_in_one_line(conn, monkeypatch):
    add_company(conn, FakeEdgar(), "SPCX")
    client = real_client(monkeypatch, httpx.RemoteProtocolError("Server disconnected"))
    new, failures, _ = discover(conn, client)
    assert new == 0
    assert failures == {
        "SPACE EXPLORATION TECHNOLOGIES CORP": "RemoteProtocolError: Server disconnected"
    }


@pytest.mark.parametrize(
    "error", [httpx.RemoteProtocolError("Server disconnected"), httpx.ReadTimeout("timed out")]
)
def test_watch_add_reports_a_connection_error_in_one_line(monkeypatch, capsys, error):
    rolled_back = []

    class Context:
        def __enter__(self):
            return SimpleNamespace(rollback=lambda: rolled_back.append(1), commit=lambda: None)

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(cli, "connect", lambda: Context())
    monkeypatch.setattr(cli, "EdgarClient", lambda: real_client(monkeypatch, error))
    assert cli.main(["watch", "add", "JNJ"]) == 1
    err = capsys.readouterr().err
    assert err == f"error: SEC request failed, {type(error).__name__}: {error}\n"
    assert "Secret" not in err and "secret" not in err and rolled_back


def test_a_block_page_on_an_index_page_stops_the_run_like_a_403(conn):
    add_company(conn, FakeEdgar(), "SPCX")
    add_company(conn, FakeEdgar(), "JNJ")
    add_company(conn, FakeEdgar(), "FRGN")
    client = FakeEdgar(answers={INDEX_8K: BLOCK_PAGE})
    new, failures, _ = discover(conn, client)
    assert len(docs(conn, "SPACE%")) == 4
    assert "8-K" not in [t for t, _ in docs(conn, "JOHNSON%")]
    assert failures == {
        "JOHNSON & JOHNSON": "blocked by SEC: block page; "
        "run stopped, the remaining companies were not checked"
    }
    assert FRGN not in client.requested and docs(conn, "FOREIGN%") == []
    # nothing was marked known by mistake: the next run finds the whole filing
    assert discover(conn, FakeEdgar())[0] == 7  # all of JNJ, 8-K and exhibits too, and FRGN


def test_a_page_that_is_not_an_index_fails_its_filing_and_is_retried(conn):
    add_company(conn, FakeEdgar(), "JNJ")
    new, failures, _ = discover(conn, FakeEdgar(answers={INDEX_8K: NOT_AN_INDEX}))
    assert new == 3
    assert list(failures) == ["JOHNSON & JOHNSON filing 0000200406-26-000189"]
    assert "Document Format Files" in failures["JOHNSON & JOHNSON filing 0000200406-26-000189"]
    assert discover(conn, FakeEdgar()) == (3, {}, [])


def test_a_block_page_instead_of_the_ticker_list_is_blocking(conn):
    with pytest.raises(Blocked, match="block page"):
        add_company(conn, FakeEdgar(answers={watchlist.TICKERS_URL: BLOCK_PAGE}), "JNJ")


def cli_without_connection(monkeypatch):
    class Context:
        def __enter__(self):
            return SimpleNamespace(rollback=lambda: None, commit=lambda: None)

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(cli, "connect", lambda: Context())


@pytest.mark.parametrize("command", [["watch", "add", "JNJ"], ["discover"], ["download"]])
def test_a_missing_user_agent_is_one_clear_line(monkeypatch, capsys, command):
    cli_without_connection(monkeypatch)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    assert cli.main(command) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err.startswith("error: SEC_USER_AGENT is not set")
    assert len(out.err.splitlines()) == 1


def test_watch_add_reports_blocking_in_one_line(monkeypatch, capsys):
    cli_without_connection(monkeypatch)
    client = FakeEdgar(answers={watchlist.TICKERS_URL: BLOCK_PAGE})
    monkeypatch.setattr(cli, "EdgarClient", lambda: FakeEdgarContext(client))
    assert cli.main(["watch", "add", "JNJ"]) == 1
    assert capsys.readouterr().err == "error: SEC request failed, blocked by SEC: block page\n"


class FakeEdgarContext:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *exc):
        return None


def test_cli_exits_non_zero_when_a_company_failed(monkeypatch, capsys):
    class Context:
        def __enter__(self):
            return SimpleNamespace(commit=lambda: None)

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(cli, "connect", lambda: Context())
    monkeypatch.setattr(cli, "EdgarClient", lambda: Context())
    monkeypatch.setattr(
        cli.watchlist, "discover", lambda conn, client: (3, {"Acme": "boom"}, ["Acme: careful"])
    )
    assert cli.main(["discover"]) == 1
    out = capsys.readouterr()
    assert "queued 3 new documents" in out.out and "FAILED Acme: boom" in out.err
    assert "WARNING Acme: careful" in out.err
    monkeypatch.setattr(cli.watchlist, "discover", lambda conn, client: (3, {}, ["Acme: careful"]))
    assert cli.main(["discover"]) == 0  # a warning is not a failure

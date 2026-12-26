import gzip
import hashlib
import os
from datetime import timedelta

import httpx
import pytest

from ledgerlens import __main__ as cli
from ledgerlens.db import connect
from ledgerlens.downloader import (
    MAX_ATTEMPTS,
    OUTAGE_STOP,
    download_pending,
    repair,
    retry_failed,
)
from ledgerlens.edgar.client import EdgarClient

BASE = "https://www.sec.gov/Archives/edgar/data/1/"


def response(url, status=200, content=b"<html>filing</html>", headers=None):
    headers = {"content-type": "text/html", **(headers or {})}
    return httpx.Response(
        status, content=content, headers=headers, request=httpx.Request("GET", url)
    )


class FakeClient:
    """Answers from a {url: Response or exception} map; raises on error status like EdgarClient."""

    def __init__(self, answers):
        self.answers = answers
        self.requested = []

    def get(self, url):
        self.requested.append(url)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        answer.raise_for_status()
        return answer


@pytest.fixture(autouse=True)
def raw_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RAW_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def queue(conn):
    """Insert queued documents, committed because the downloader commits. Removed afterwards."""
    (entity_id,) = conn.execute(
        "INSERT INTO entities (kind, name, country) VALUES ('company', 'Acme', 'US') RETURNING id"
    ).fetchone()
    conn.commit()

    def add(name, published="2025-01-01", source="edgar"):
        doc_id = conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at) VALUES (%s, %s, %s, 'f', '10-K', %s, %s) RETURNING id",
            (entity_id, source, name, BASE + name, published),
        ).fetchone()[0]
        conn.commit()
        return doc_id

    yield add
    conn.rollback()
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM entities")
    conn.commit()


def row(conn, doc_id):
    return conn.execute(
        "SELECT status, attempts, last_error, sha256, storage_path, content_type, fetched_at "
        "FROM documents WHERE id = %s",
        (doc_id,),
    ).fetchone()


def make_due(conn, doc_id):
    conn.execute("UPDATE documents SET next_attempt_at = now() WHERE id = %s", (doc_id,))
    conn.commit()


def test_success_stores_original_bytes_and_fields(conn, queue, raw_dir):
    doc = queue("a.htm")
    body = b"<html>original \xc3\xa9</html>"
    client = FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=body)})
    assert download_pending(conn, client) == (1, {})
    status, attempts, error, sha, path, content_type, fetched_at = row(conn, doc)
    assert (status, attempts, error) == ("downloaded", 0, None)
    assert sha == hashlib.sha256(body).hexdigest()
    assert path == f"{sha[:2]}/{sha}.htm"  # relative to raw_dir
    assert (raw_dir / path).read_bytes() == body
    assert content_type == "text/html"
    assert fetched_at is not None
    assert [p.name for p in (raw_dir / sha[:2]).iterdir()] == [f"{sha}.htm"]  # no temp files


def test_identical_content_shares_one_file(conn, queue, raw_dir):
    first, second = queue("a.htm"), queue("b.html")
    same = b"same bytes"
    client = FakeClient(
        {
            BASE + "a.htm": response(BASE + "a.htm", content=same),
            BASE + "b.html": response(BASE + "b.html", content=same),
        }
    )
    assert download_pending(conn, client)[0] == 2
    assert row(conn, first)[4] == row(conn, second)[4]
    assert len([p for p in raw_dir.rglob("*") if p.is_file()]) == 1


def test_damaged_existing_file_is_replaced(conn, queue, raw_dir):
    doc = queue("a.htm")
    body = b"good"
    sha = hashlib.sha256(body).hexdigest()
    (raw_dir / sha[:2]).mkdir()
    (raw_dir / sha[:2] / f"{sha}.htm").write_bytes(b"damaged")
    download_pending(conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=body)}))
    assert (raw_dir / row(conn, doc)[4]).read_bytes() == body


def test_newest_first_and_limit(conn, queue):
    old, new = queue("old.htm", "2020-01-01"), queue("new.htm", "2025-06-01")
    client = FakeClient(
        {BASE + n: response(BASE + n, content=n.encode()) for n in ("old.htm", "new.htm")}
    )
    assert download_pending(conn, client, limit=1) == (1, {})
    assert client.requested == [BASE + "new.htm"]
    assert row(conn, new)[0] == "downloaded" and row(conn, old)[0] == "queued"


def test_only_edgar_source(conn, queue):
    other = queue("a.htm", source="other")
    client = FakeClient({})
    assert download_pending(conn, client) == (0, {})
    assert row(conn, other)[0] == "queued"


def test_transient_failure_backs_off_then_succeeds(conn, queue):
    doc = queue("a.htm")
    url = BASE + "a.htm"
    failing = FakeClient({url: response(url, status=503)})
    count, failures = download_pending(conn, failing)
    assert (count, failures) == (0, {doc: "HTTP 503"})
    assert row(conn, doc)[:3] == ("queued", 1, "HTTP 503")
    delay = conn.execute(
        "SELECT next_attempt_at - now() FROM documents WHERE id = %s", (doc,)
    ).fetchone()[0]
    assert timedelta(minutes=4) < delay <= timedelta(minutes=5)

    assert download_pending(conn, failing) == (0, {})  # not due yet
    assert len(failing.requested) == 1

    make_due(conn, doc)
    download_pending(conn, FakeClient({url: response(url, status=503)}))
    delay = conn.execute(
        "SELECT next_attempt_at - now() FROM documents WHERE id = %s", (doc,)
    ).fetchone()[0]
    assert timedelta(minutes=9) < delay <= timedelta(minutes=10)

    make_due(conn, doc)
    assert download_pending(conn, FakeClient({url: response(url)}))[0] == 1
    status, attempts, error, *_ = row(conn, doc)
    assert (status, attempts, error) == ("downloaded", 2, None)


def test_gives_up_after_max_attempts(conn, queue):
    doc = queue("a.htm")
    url = BASE + "a.htm"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        make_due(conn, doc)
        _, failures = download_pending(conn, FakeClient({url: response(url, status=500)}))
        assert failures == {doc: "HTTP 500"}
        assert row(conn, doc)[:2] == ("failed" if attempt == MAX_ATTEMPTS else "queued", attempt)
    make_due(conn, doc)
    client = FakeClient({})
    assert download_pending(conn, client) == (0, {})
    assert client.requested == []


@pytest.mark.parametrize("status", [404, 410])
def test_permanent_error_fails_at_once(conn, queue, status):
    doc = queue("a.htm")
    count, failures = download_pending(
        conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm", status=status)})
    )
    assert (count, failures) == (0, {doc: f"HTTP {status}"})
    assert row(conn, doc)[:3] == ("failed", 1, f"HTTP {status}")


@pytest.mark.parametrize("status", [403, 429])
def test_blocking_status_stops_the_run(conn, queue, status):
    newest, middle, oldest = (
        queue("c.htm", "2025-03-01"),
        queue("b.htm", "2025-02-01"),
        queue("a.htm"),
    )
    client = FakeClient(
        {BASE + "c.htm": response(BASE + "c.htm", status=status, headers={"retry-after": "1800"})}
    )
    count, failures = download_pending(conn, client)
    assert count == 0 and list(failures) == [newest]
    assert client.requested == [BASE + "c.htm"]  # nothing else was tried
    assert row(conn, newest)[:2] == ("queued", 0)  # attempt not counted
    assert row(conn, middle)[:2] == ("queued", 0) and row(conn, oldest)[:2] == ("queued", 0)
    delay = conn.execute(
        "SELECT next_attempt_at - now() FROM documents WHERE id = %s", (newest,)
    ).fetchone()[0]
    assert timedelta(minutes=29) < delay <= timedelta(minutes=30)  # Retry-After is longer


def test_blocking_without_retry_after_waits_at_least_ten_minutes(conn, queue):
    doc = queue("a.htm")
    download_pending(conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm", status=429)}))
    delay = conn.execute(
        "SELECT next_attempt_at - now() FROM documents WHERE id = %s", (doc,)
    ).fetchone()[0]
    assert timedelta(minutes=9) < delay <= timedelta(minutes=10)


def test_empty_body_is_a_failure_and_nothing_is_stored(conn, queue, raw_dir):
    doc = queue("a.htm")
    count, failures = download_pending(
        conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=b"")})
    )
    assert (count, failures) == (0, {doc: "empty body"})
    assert row(conn, doc)[:2] == ("queued", 1)
    assert list(raw_dir.iterdir()) == []


@pytest.mark.parametrize(
    "page",
    [
        b"<html><head><title>SEC.gov | Request Rate Threshold Exceeded</title></head></html>",
        b"<html><body>Your Request Originates from an Undeclared Automated Tool</body></html>",
    ],
)
def test_block_page_is_not_stored_and_stops_the_run(conn, queue, raw_dir, page):
    first, second = queue("b.htm", "2025-02-01"), queue("a.htm")
    client = FakeClient({BASE + "b.htm": response(BASE + "b.htm", content=page)})
    count, failures = download_pending(conn, client)
    assert count == 0 and list(failures) == [first]
    assert client.requested == [BASE + "b.htm"]
    assert row(conn, first)[:2] == ("queued", 0)
    assert row(conn, second)[:2] == ("queued", 0)
    assert list(raw_dir.iterdir()) == []


def test_large_filing_mentioning_the_phrase_is_kept(conn, queue):
    doc = queue("a.htm")
    body = b"<html>An undeclared automated tool is discussed here.</html>" + b" " * 30_000
    assert (
        download_pending(
            conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=body)})
        )[0]
        == 1
    )
    assert row(conn, doc)[0] == "downloaded"


def test_error_text_has_no_headers(conn, queue):
    doc = queue("a.htm")
    secret = httpx.ConnectError("refused")
    secret.request = httpx.Request(
        "GET", BASE + "a.htm", headers={"User-Agent": "Me me@example.com"}
    )
    download_pending(conn, FakeClient({BASE + "a.htm": secret}))
    assert "me@example.com" not in row(conn, doc)[2]


def test_local_error_raises_without_using_an_attempt(conn, queue, monkeypatch):
    doc = queue("a.htm")
    monkeypatch.setattr(
        "ledgerlens.downloader._store", lambda *a: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(OSError):
        download_pending(conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm")}))
    conn.rollback()
    assert row(conn, doc)[:2] == ("queued", 0)


def test_skip_locked_two_connections(conn, queue, test_url):
    held, free = queue("held.htm", "2025-06-01"), queue("free.htm", "2025-01-01")
    client = FakeClient(
        {BASE + n: response(BASE + n, content=n.encode()) for n in ("held.htm", "free.htm")}
    )
    other = connect(test_url)
    try:
        other.execute("SELECT id FROM documents WHERE id = %s FOR UPDATE", (held,))
        assert download_pending(conn, client) == (1, {})
        assert client.requested == [BASE + "free.htm"]
        assert row(conn, free)[0] == "downloaded" and row(conn, held)[0] == "queued"
    finally:
        other.rollback()
        other.close()
    assert download_pending(conn, client)[0] == 1  # a released claim is picked up again


def test_rerun_downloads_nothing(conn, queue):
    queue("a.htm")
    client = FakeClient({BASE + "a.htm": response(BASE + "a.htm")})
    assert download_pending(conn, client)[0] == 1
    assert download_pending(conn, client) == (0, {})
    assert client.requested == [BASE + "a.htm"]


# Outage


def test_connection_errors_use_no_attempt_however_long_they_last(conn, queue):
    doc = queue("a.htm")
    url = BASE + "a.htm"
    for _ in range(3 * MAX_ATTEMPTS):  # far more than the attempts allowed
        make_due(conn, doc)
        _, failures = download_pending(conn, FakeClient({url: httpx.ConnectTimeout("timed out")}))
        assert failures == {doc: "ConnectTimeout: timed out"}
    assert row(conn, doc)[:3] == ("queued", 0, "ConnectTimeout: timed out")
    delay = conn.execute(
        "SELECT next_attempt_at - now() FROM documents WHERE id = %s", (doc,)
    ).fetchone()[0]
    assert timedelta(minutes=4) < delay <= timedelta(minutes=5)
    make_due(conn, doc)
    assert download_pending(conn, FakeClient({url: response(url)}))[0] == 1  # back online


@pytest.mark.parametrize(
    "answer",
    [httpx.RemoteProtocolError("Server disconnected"), 502],
    ids=["connection error", "5xx"],
)
def test_a_series_of_errors_stops_the_run_and_leaves_the_rest_queued(conn, queue, answer):
    docs = [queue(f"{i}.htm", f"2025-01-0{i + 1}") for i in range(5)]  # the last is newest
    newest_first = docs[::-1]
    answers = {
        BASE + f"{i}.htm": answer
        if isinstance(answer, Exception)
        else response(BASE + f"{i}.htm", status=answer)
        for i in range(5)
    }
    client = FakeClient(answers)
    count, failures = download_pending(conn, client)
    assert count == 0 and len(client.requested) == OUTAGE_STOP
    assert list(failures) == newest_first[:OUTAGE_STOP]
    assert "in a row" in failures[newest_first[OUTAGE_STOP - 1]]
    assert "stays queued" in failures[newest_first[OUTAGE_STOP - 1]]
    assert all(row(conn, d)[0] == "queued" for d in docs)
    assert all(row(conn, d)[1] == 0 for d in newest_first[OUTAGE_STOP:])  # never tried


def test_a_success_or_another_answer_ends_a_series(conn, queue):
    a, b, c, d = (queue(f"{n}.htm", f"2025-01-0{i}") for i, n in enumerate("abcd", 1))
    client = FakeClient(
        {
            BASE + "d.htm": httpx.ConnectError("down"),
            BASE + "c.htm": httpx.ConnectError("down"),
            BASE + "b.htm": response(BASE + "b.htm", status=404),
            BASE + "a.htm": httpx.ConnectError("down"),
        }
    )
    count, failures = download_pending(conn, client)
    assert len(client.requested) == 4 and set(failures) == {a, b, c, d}  # no stop: never 3 in a row


def test_offline_for_75_minutes_fails_nothing(conn, queue):
    docs = [queue(f"{i}.htm") for i in range(4)]
    for _ in range(20):  # runs during the outage, each after the waiting time
        conn.execute("UPDATE documents SET next_attempt_at = now()")
        conn.commit()
        download_pending(
            conn, FakeClient({BASE + f"{i}.htm": httpx.ConnectError("down") for i in range(4)})
        )
    assert {row(conn, d)[:2] for d in docs} == {("queued", 0)}


def test_retry_failed_requeues_failed_downloads_only(conn, queue, raw_dir):
    gone, read_failed = queue("gone.htm"), queue("read.htm")
    download_pending(
        conn,
        FakeClient(
            {
                BASE + "gone.htm": response(BASE + "gone.htm", status=404),
                BASE + "read.htm": response(BASE + "read.htm"),
            }
        ),
    )
    conn.execute(
        "UPDATE documents SET status = 'failed', last_error = 'reader problem' WHERE id = %s",
        (read_failed,),
    )
    conn.commit()
    assert row(conn, gone)[:3] == ("failed", 1, "HTTP 404")
    assert retry_failed(conn) == 1
    assert row(conn, gone)[:3] == ("queued", 0, None)
    assert row(conn, read_failed)[:3] == ("failed", 0, "reader problem")  # a process failure
    client = FakeClient({BASE + "gone.htm": response(BASE + "gone.htm")})
    assert download_pending(conn, client)[0] == 1


# Size, time, scheme, fsync


def real_client(monkeypatch, handler, **kwargs):
    monkeypatch.setenv("SEC_USER_AGENT", "TestAgent test@example.invalid")
    return EdgarClient(transport=httpx.MockTransport(handler), **kwargs)


def test_a_file_over_the_decoded_size_limit_fails_for_good(conn, queue, raw_dir, monkeypatch):
    doc = queue("big.htm")
    bomb = gzip.compress(b"\0" * 3_000_000)  # a few KB on the wire, 3 MB decoded
    assert len(bomb) < 10_000

    def handler(request):
        return httpx.Response(200, content=bomb, headers={"content-encoding": "gzip"})

    with real_client(monkeypatch, handler, max_bytes=1_000_000) as client:
        count, failures = download_pending(conn, client)
    assert count == 0
    assert failures == {doc: "file is over the size limit of 1 MB"}
    assert row(conn, doc)[:3] == ("failed", 1, "file is over the size limit of 1 MB")
    assert not any(p.is_file() for p in raw_dir.rglob("*"))  # nothing stored, no temp file


def test_a_file_under_the_limit_is_stored_decoded(conn, queue, raw_dir, monkeypatch):
    doc = queue("a.htm")
    body = b"<html>" + b"x" * 5000 + b"</html>"

    def handler(request):
        return httpx.Response(
            200,
            content=gzip.compress(body),
            headers={"content-encoding": "gzip", "content-type": "text/html"},
        )

    with real_client(monkeypatch, handler, max_bytes=1_000_000) as client:
        assert download_pending(conn, client) == (1, {})
    assert (raw_dir / row(conn, doc)[4]).read_bytes() == body
    assert row(conn, doc)[5] == "text/html"


def test_the_total_time_per_file_is_limited(conn, queue, monkeypatch):
    doc = queue("a.htm")
    with real_client(monkeypatch, lambda r: httpx.Response(200, content=b"x"), max_seconds=-1) as c:
        _, failures = download_pending(conn, c)
    assert "ReadTimeout" in failures[doc]
    assert row(conn, doc)[:2] == ("queued", 0)  # like a connection error: no attempt used


def test_the_stored_file_is_flushed_to_disk_before_the_rename(conn, queue, monkeypatch):
    queue("a.htm")
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync") or real_fsync(fd))
    monkeypatch.setattr(os, "replace", lambda a, b: calls.append("replace") or real_replace(a, b))
    download_pending(conn, FakeClient({BASE + "a.htm": response(BASE + "a.htm")}))
    assert calls == ["fsync", "replace"]


# Repair


@pytest.fixture
def stored(conn, queue, raw_dir):
    """{name: (document id, stored sha256, path)} of downloaded documents."""

    def add(name, body=None):
        doc = queue(name)
        body = body or f"<html>{name}</html>".encode()
        client = FakeClient({BASE + name: response(BASE + name, content=body)})
        assert download_pending(conn, client)[0] == 1
        return doc, row(conn, doc)[3], raw_dir / row(conn, doc)[4]

    return add


def test_repair_restores_missing_and_damaged_files_from_sec(conn, stored):
    (d1, sha1, f1), (d2, sha2, f2), (d3, _, _) = stored("a.htm"), stored("b.htm"), stored("c.htm")
    f1.unlink()
    f2.write_bytes(b"damaged")
    before = [row(conn, d) for d in (d1, d2, d3)]
    client = FakeClient(
        {
            BASE + n: response(BASE + n, content=f"<html>{n}</html>".encode())
            for n in ("a.htm", "b.htm")
        }
    )
    assert repair(conn, client) == (3, 2, {})
    assert sorted(client.requested) == [BASE + "a.htm", BASE + "b.htm"]  # c.htm was intact
    assert hashlib.sha256(f1.read_bytes()).hexdigest() == sha1
    assert hashlib.sha256(f2.read_bytes()).hexdigest() == sha2
    assert [row(conn, d) for d in (d1, d2, d3)] == before  # only the files changed
    assert repair(conn, FakeClient({})) == (3, 0, {})  # nothing left to repair


def test_repair_does_not_replace_the_evidence_when_sec_serves_other_bytes(conn, stored):
    doc, sha, file = stored("a.htm")
    file.write_bytes(b"damaged")
    before = row(conn, doc)
    client = FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=b"<html>changed</html>")})
    checked, restored, failures = repair(conn, client)
    assert (checked, restored) == (1, 0)
    assert "different bytes" in failures[doc] and sha in failures[doc]
    assert file.read_bytes() == b"damaged"  # not touched either
    assert row(conn, doc) == before


def test_repair_brings_back_a_document_that_failed_because_its_file_was_damaged(conn, stored):
    doc, sha, file = stored("a.htm")
    other, _, _ = stored("b.htm")
    conn.execute(
        "UPDATE documents SET status = 'failed', last_error = 'file does not match its stored "
        "sha256' WHERE id = %s",
        (doc,),
    )
    conn.execute(
        "UPDATE documents SET status = 'failed', last_error = 'reader' WHERE id = %s", (other,)
    )
    conn.commit()
    file.write_bytes(b"damaged")
    client = FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=b"<html>a.htm</html>")})
    assert repair(conn, client) == (2, 1, {})
    assert row(conn, doc)[:3] == ("downloaded", 0, None)
    assert row(conn, other)[0] == "failed"  # its file was fine: it failed for another reason


def test_repair_stops_when_most_originals_are_missing(conn, stored, raw_dir, tmp_path, monkeypatch):
    for name in ("a.htm", "b.htm", "c.htm"):
        stored(name)
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    monkeypatch.setenv("RAW_DIR", str(elsewhere))  # the wrong folder
    client = FakeClient({})
    with pytest.raises(ValueError, match="3 of 3 originals are missing"):
        repair(conn, client)
    assert client.requested == []
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(ValueError, match="not a folder"):
        repair(conn, client)


def test_repair_stops_when_sec_blocks_and_reports_other_problems(conn, stored):
    a, _, fa = stored("a.htm")
    b, _, fb = stored("b.htm")
    c, _, fc = stored("c.htm")
    d, _, fd = stored("d.htm")
    for f in (fa, fb, fc):
        f.write_bytes(b"damaged")
    client = FakeClient(
        {
            BASE + "a.htm": response(BASE + "a.htm", status=404),
            BASE + "b.htm": response(BASE + "b.htm", status=429),
        }
    )
    checked, restored, failures = repair(conn, client)
    assert (checked, restored) == (4, 0)
    assert failures == {a: "HTTP 404", b: "blocked by SEC: HTTP 429"}
    assert client.requested == [BASE + "a.htm", BASE + "b.htm"]  # stopped at the block
    assert fd.read_bytes() == b"<html>d.htm</html>"


def test_repair_restores_a_shared_file_once(conn, stored, raw_dir):
    same = b"same bytes"
    (_, _, f1), (_, _, f2) = stored("a.htm", same), stored("b.html", same)
    stored("c.htm")  # an intact one, so that the missing file is not "most of them"
    assert f1 == f2
    f1.unlink()
    client = FakeClient({BASE + "a.htm": response(BASE + "a.htm", content=same)})
    assert repair(conn, client) == (2, 1, {})
    assert client.requested == [BASE + "a.htm"]
    assert f1.read_bytes() == same


# Command line


class _Context:
    def __init__(self, value=None):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *exc):
        return None


def test_cli_repair_and_retry_failed(monkeypatch, capsys):
    monkeypatch.setattr(cli, "connect", lambda: _Context())
    monkeypatch.setattr(cli, "EdgarClient", lambda: _Context())
    monkeypatch.setattr(cli, "repair", lambda conn, client: (5, 2, {7: "different bytes"}))
    assert cli.main(["download", "--repair"]) == 1
    out = capsys.readouterr()
    assert "checked 5 originals, restored 2" in out.out
    assert "FAILED document 7: different bytes" in out.err

    def too_many_missing(conn, client):
        raise ValueError("4 of 5 originals are missing from x: is RAW_DIR right?")

    monkeypatch.setattr(cli, "repair", too_many_missing)
    assert cli.main(["download", "--repair"]) == 2
    assert "error: 4 of 5 originals are missing" in capsys.readouterr().err

    monkeypatch.setattr(cli, "retry_failed", lambda conn: 3)
    monkeypatch.setattr(cli, "download_pending", lambda conn, client, limit: (1, {}))
    assert cli.main(["download", "--retry-failed"]) == 0
    assert capsys.readouterr().out == "queued 3 failed downloads again\ndownloaded 1 documents\n"
    with pytest.raises(SystemExit):  # the two options exclude each other
        cli.main(["download", "--repair", "--retry-failed"])

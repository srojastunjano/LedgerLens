import json
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from ledgerlens.edgar.client import EdgarClient, is_block_page
from ledgerlens.edgar.finder import (
    DEFAULT_DOC_TYPES,
    Blocked,
    find_documents,
    get_json,
    unsupported_forms,
    unsupported_warning,
)

FIXTURES = Path(__file__).parent / "fixtures" / "edgar"
JNJ = "https://data.sec.gov/submissions/CIK0000200406.json"
JNJ_PAGE = "https://data.sec.gov/submissions/CIK0000200406-submissions-001.json"
SPCX = "https://data.sec.gov/submissions/CIK0001181412.json"
GOOG = "https://data.sec.gov/submissions/CIK0001652044.json"
FRGN = "https://data.sec.gov/submissions/CIK0009999990.json"  # synthetic: no real company
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/200406/"
INDEX_8K = ARCHIVE + "000020040626000189/0000200406-26-000189-index.htm"
INDEX_8KA = ARCHIVE + "000020040625000007/0000200406-25-000007-index.htm"
INDEX_10K = ARCHIVE + "000020040618000005/0000200406-18-000005-index.htm"
INDEX_10KT = (
    "https://www.sec.gov/Archives/edgar/data/9999990/"
    "000999999026000020/0009999990-26-000020-index.htm"
)
ROUTES = {
    "https://www.sec.gov/files/company_tickers.json": "company_tickers.json",
    JNJ: "jnj_submissions.json",
    JNJ_PAGE: "jnj_submissions_001.json",
    SPCX: "spcx_submissions.json",
    FRGN: "frgn_submissions.json",
    GOOG: "goog_submissions.json",
    INDEX_8K: "index_0000200406-26-000189.html",
    INDEX_8KA: "index_0000200406-25-000007.html",
}


def index_page(*files):
    """A filing index page listing (type, href) files."""
    rows = "".join(
        f'<tr><td>{i}</td><td>{t}</td><td><a href="{href}">x</a></td><td>{t}</td><td>10</td></tr>'
        for i, (t, href) in enumerate(files, 1)
    )
    return f'<html><body><table class="tableFile">{rows}</table></body></html>'.encode()


ANNUAL_INDEXES = {  # annual reports without an EX-13, unless a test answers something else
    INDEX_10K: index_page(("10-K", "/Archives/x/annual.htm")),
    INDEX_10KT: index_page(("10-KT", "/Archives/x/annual.htm")),
}


class FakeEdgar:
    """Serves the trimmed real responses in fixtures/edgar. An unknown URL is an error."""

    def __init__(self, fail: dict[str, Exception] | None = None, answers: dict | None = None):
        self.fail = fail or {}
        # url -> bytes served instead of the fixture
        self.answers = ANNUAL_INDEXES | (answers or {})
        self.requested: list[str] = []

    def get(self, url: str) -> httpx.Response:
        self.requested.append(url)
        if url in self.fail:
            raise self.fail[url]
        if url in self.answers:
            return httpx.Response(200, content=self.answers[url])
        return httpx.Response(200, content=(FIXTURES / ROUTES[url]).read_bytes())


def find_all(cik, cutoff, doc_types=None, known=(), client=None, entity_id=1):
    extra = {} if doc_types is None else {"doc_types": doc_types}
    return find_documents(
        client or FakeEdgar(), entity_id, cik, cutoff, known_filings=known, **extra
    )


def find(*args, **kwargs):
    return find_all(*args, **kwargs).documents


def test_default_types_include_amendments_and_exclude_s1_amendments_and_others():
    docs = find("1181412", date(2026, 1, 1))
    assert sorted(d.doc_type for d in docs) == ["4", "4/A", "424B4", "S-1"]  # no S-1/A, FWP, D


def test_form4_queues_raw_xml_not_rendered_path():
    (form4,) = [d for d in find("1181412", date(2026, 1, 1)) if d.doc_type == "4"]
    assert form4.source_doc_id == "0001104659-26-140710/tm2632362-2_4seq1.xml"
    assert form4.url == (
        "https://www.sec.gov/Archives/edgar/data/1181412/000110465926140710/tm2632362-2_4seq1.xml"
    )
    assert form4.filing_ref == "0001104659-26-140710"
    assert form4.source == "edgar"
    assert form4.period_end == date(2026, 12, 21)


def test_8k_queues_main_document_and_ex99_exhibits_only():
    docs = [d for d in find("200406", date(2026, 1, 1)) if d.filing_ref == "0000200406-26-000189"]
    assert [(d.doc_type, d.source_doc_id.split("/")[1]) for d in docs] == [
        ("8-K", "jnj-20261013.htm"),
        ("EX-99.1", "a2026q3exhibit991.htm"),
        ("EX-99.2", "a2026q3exhibit992.htm"),
    ]
    assert docs[1].url == ARCHIVE + "000020040626000189/a2026q3exhibit991.htm"
    assert docs[0].period_end == date(2026, 10, 13)


def test_8k_amendment_exhibits_are_queued_too():
    docs = find("200406", date(2025, 1, 1))
    assert [d.doc_type for d in docs if d.filing_ref == "0000200406-25-000007"] == [
        "8-K/A",
        "EX-99.1",
    ]


@pytest.mark.parametrize("form", ["10-K", "10-K/A", "10-KT", "10-KT/A"])
def test_annual_report_queues_its_ex13_after_the_main_document(form):
    # XBRL files are linked through the viewer (/ix?doc=...), as on IBM's real index pages.
    page = index_page(
        ("10-K", "/ix?doc=/Archives/x/main.htm"),
        ("EX-13", "/ix?doc=/Archives/x/annual_d2.htm"),
        ("EX-13.1", "/Archives/x/more.htm"),
        ("EX-99.1", "/Archives/x/other.htm"),
        ("EX-31.1", "/Archives/x/cert.htm"),
    )
    older = json.loads((FIXTURES / ROUTES[JNJ_PAGE]).read_bytes())
    older["form"][older["accessionNumber"].index("0000200406-18-000005")] = form
    client = FakeEdgar(answers={INDEX_10K: page, JNJ_PAGE: json.dumps(older).encode()})
    main, *exhibits = find("200406", date(2018, 1, 1), [form], client=client)
    assert main.doc_type == form
    assert [(d.doc_type, d.source_doc_id) for d in exhibits] == [
        ("EX-13", "0000200406-18-000005/annual_d2.htm"),
        ("EX-13.1", "0000200406-18-000005/more.htm"),
    ]
    assert exhibits[0].url == ARCHIVE + "000020040618000005/annual_d2.htm"
    assert {d.filing_ref for d in exhibits} == {main.filing_ref}


def test_an_8k_with_an_ex13_queues_only_its_ex99():
    page = index_page(("8-K", "/a/x.htm"), ("EX-13", "/a/y.htm"), ("EX-99", "/a/z.htm"))
    docs = find("200406", date(2026, 1, 1), ["8-K"], client=FakeEdgar(answers={INDEX_8K: page}))
    assert [d.doc_type for d in docs if d.filing_ref == "0000200406-26-000189"] == [
        "8-K",
        "EX-99",
    ]


def test_other_forms_get_no_index_page_fetch_and_one_row():
    client = FakeEdgar()
    docs = find("200406", date(2026, 1, 1), ["10-Q", "4", "4/A"], client=client)
    assert sorted(d.doc_type for d in docs) == ["10-Q", "4", "4/A"]
    assert client.requested == [JNJ]


def test_doc_types_override_and_excluded_forms():
    docs = find("200406", date(2026, 1, 1), ["10-Q"])
    assert [d.doc_type for d in docs] == ["10-Q"]  # 13F-HR and the rest are never returned


def test_cutoff_excludes_older_filings_and_skips_older_pages():
    client = FakeEdgar()
    docs = find("200406", date(2025, 1, 1), client=client)
    assert "0000200406-24-000036" not in {d.filing_ref for d in docs}  # 8-K/A 2024-04-16
    assert "0000200406-25-000007" in {d.filing_ref for d in docs}  # 2025-01-22
    assert JNJ_PAGE not in client.requested


def test_older_pages_are_followed_when_the_cutoff_needs_them():
    client = FakeEdgar()
    docs = find("200406", date(2018, 1, 1), ["10-K", "DEF 14A"], client=client)
    assert sorted(d.doc_type for d in docs) == ["10-K", "DEF 14A"]
    assert {d.filing_ref for d in docs} == {"0000200406-18-000005", "0000200406-18-000009"}
    assert JNJ_PAGE in client.requested
    # the page that ends in 2003 is before the cutoff and is never requested
    assert not any("submissions-002" in u for u in client.requested)


def test_known_filings_are_not_looked_up_again():
    client = FakeEdgar()
    docs = find("200406", date(2026, 1, 1), known={"0000200406-26-000189"}, client=client)
    assert "0000200406-26-000189" not in {d.filing_ref for d in docs}
    assert INDEX_8K not in client.requested


def test_published_at_is_the_acceptance_moment():
    # The filing index page shows the acceptance time in Eastern time.
    index = (FIXTURES / ROUTES[INDEX_8K]).read_text()
    shown = index.split(">Accepted<")[1].split('class="info">')[1].split("<")[0]  # 08:12:35
    eastern = datetime.fromisoformat(shown).replace(tzinfo=ZoneInfo("America/New_York"))
    (main,) = [
        d for d in find("200406", date(2026, 1, 1)) if d.doc_type == "8-K" and "189" in d.filing_ref
    ]
    assert main.published_at == eastern
    assert main.published_at == datetime(2026, 10, 13, 12, 12, 35, tzinfo=UTC)


def test_a_failing_request_raises_and_returns_nothing():
    client = FakeEdgar(fail={INDEX_8K: httpx.ConnectError("down")})
    with pytest.raises(httpx.ConnectError):
        find("200406", date(2026, 1, 1), client=client)


def status_error(url, status):
    return httpx.HTTPStatusError(
        "boom", request=httpx.Request("GET", url), response=httpx.Response(status)
    )


def test_a_missing_index_page_fails_that_filing_only():
    client = FakeEdgar(fail={INDEX_8K: status_error(INDEX_8K, 404)})
    found = find_all("200406", date(2026, 1, 1), client=client)
    assert found.failed == {"0000200406-26-000189": "index page: HTTP 404"}
    assert "0000200406-26-000189" not in {d.filing_ref for d in found.documents}  # not even the 8-K
    assert sorted(d.doc_type for d in found.documents).count("10-Q") == 1  # the rest is found


@pytest.mark.parametrize("status", [403, 429])
def test_blocking_stops_the_search_and_keeps_what_was_found(status):
    client = FakeEdgar(fail={INDEX_8KA: status_error(INDEX_8KA, status)})
    with pytest.raises(Blocked) as blocked:
        find_all("200406", date(2025, 1, 1), client=client)
    assert str(blocked.value) == f"blocked by SEC: HTTP {status}"
    kept = {d.filing_ref for d in blocked.value.found.documents}
    assert "0000200406-26-000189" in kept  # a complete filing found before the block
    assert "0000200406-25-000007" not in kept  # the filing that was being read


@pytest.mark.parametrize("url", [JNJ, JNJ_PAGE])
def test_blocking_on_a_submissions_page_is_blocking_too(url):
    client = FakeEdgar(fail={url: status_error(url, 429)})
    with pytest.raises(Blocked) as blocked:
        find_all("200406", date(2018, 1, 1), client=client)
    assert blocked.value.found.documents == []


def test_10_kt_is_collected():
    assert {"10-KT", "10-KT/A"} <= set(DEFAULT_DOC_TYPES)
    assert [d.doc_type for d in find("9999990", date(2026, 1, 1))] == ["10-KT"]


def test_unsupported_forms_are_counted_not_collected():
    found = find_all("9999990", date(2026, 1, 1))
    assert dict(found.unsupported) == {"6-K": 2, "20-F": 1}  # the 6-K of 2025 is out of the window
    assert [d.doc_type for d in found.documents] == ["10-KT"]
    assert unsupported_warning(found.unsupported) == (
        "3 filings skipped (1 20-F, 2 6-K): these forms are not collected"
    )
    assert unsupported_warning(find_all("200406", date(2026, 1, 1)).unsupported) is None
    # a company that asks for the forms is not told they are skipped
    asked = find_all("9999990", date(2026, 1, 1), ["6-K", "20-F"])
    assert asked.unsupported == {} and len(asked.documents) == 3


def test_unsupported_forms_takes_one_request():
    client = FakeEdgar()
    assert dict(unsupported_forms(client, "9999990", date(2026, 1, 1))) == {"6-K": 2, "20-F": 1}
    assert client.requested == [FRGN]


# EdgarClient


@pytest.fixture(autouse=True)
def raw_dir(tmp_path, monkeypatch):
    """The clients keep their rate-limit file next to RAW_DIR: keep it out of the repository."""
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "data" / "raw"))


def make_client(handler, monkeypatch, **kwargs):
    monkeypatch.setenv("SEC_USER_AGENT", "TestAgent test@example.invalid")
    return EdgarClient(transport=httpx.MockTransport(handler), **kwargs)


def test_client_sends_user_agent_and_raises_for_error_status(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.headers["user-agent"])
        return httpx.Response(404 if request.url.path == "/missing" else 200, json={})

    with make_client(handler, monkeypatch) as client:
        client.get("https://data.sec.gov/ok")
        with pytest.raises(httpx.HTTPStatusError):
            client.get("https://data.sec.gov/missing")
    assert seen == ["TestAgent test@example.invalid"] * 2


def test_client_refuses_other_hosts(monkeypatch):
    def handler(request):
        raise AssertionError("must not be sent")

    with make_client(handler, monkeypatch) as client, pytest.raises(ValueError):
        client.get("https://example.com/")
    with make_client(handler, monkeypatch) as client, pytest.raises(ValueError):
        client.get("https://evilsec.gov/")


@pytest.fixture
def slots(monkeypatch):
    """Every slot the limiter reserves, in any client of this process (the real method runs).
    The limiter's promise is about these: a request is sent at or after its slot, and slots are
    an interval apart. When the requests actually arrive also depends on how soon the system
    wakes each sleeping thread, which a busy machine delays by tens of milliseconds, so the
    spacing of arrival times is not something to assert."""
    reserved = []
    reserve = EdgarClient._reserve_slot

    def record(self):
        reserved.append(slot := reserve(self))
        return slot

    monkeypatch.setattr(EdgarClient, "_reserve_slot", record)
    return reserved


def assert_within_rate(slots, per_second, count):
    """`count` slots, an interval apart, so no 1-second window holds more than per_second."""
    slots = sorted(slots)
    assert len(slots) == count
    # Epoch seconds are only exact to about 2e-7, hence the margins.
    assert all(b - a >= 1 / per_second - 1e-6 for a, b in zip(slots, slots[1:], strict=False))
    assert all(sum(t <= s < t + 1 - 1e-4 for s in slots) <= per_second for t in slots)


def assert_sent_at_or_after_the_slots(arrivals, slots):
    """The k-th earliest arrival cannot precede the k-th earliest slot (waking late is fine)."""
    pairs = zip(sorted(arrivals), sorted(slots), strict=True)
    assert all(arrival >= slot - 0.01 for arrival, slot in pairs)  # 10 ms for the two clocks


def test_client_rate_limit_holds_across_threads(monkeypatch, slots):
    arrivals = []

    def handler(request):
        arrivals.append(time.time())
        return httpx.Response(200, json={})

    with make_client(handler, monkeypatch, max_per_second=20) as client:

        def five_requests():
            for _ in range(5):
                client.get("https://data.sec.gov/x")

        threads = [threading.Thread(target=five_requests) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert_within_rate(slots, 20, 20)
    assert max(slots) - min(slots) >= 19 / 20 - 1e-6  # 20 requests at 20/s take about 0.95 s
    assert_sent_at_or_after_the_slots(arrivals, slots)


def test_a_long_queue_of_waiting_requests_keeps_the_rate(monkeypatch):
    # 40 requests asking at the same moment at 8/s queue up 5 seconds deep. A queue is not a
    # wrong clock: no slot may be handed out twice, however far ahead the queue reaches.
    now = 1_000_000.0
    monkeypatch.setattr(
        "ledgerlens.edgar.client.time",
        SimpleNamespace(time=lambda: now, sleep=lambda s: None, monotonic=time.monotonic),
    )
    with make_client(lambda r: httpx.Response(200, json={}), monkeypatch, max_per_second=8) as c:
        slots = [c._reserve_slot() for _ in range(40)]
    assert slots == [now + k / 8 for k in range(40)]
    assert_within_rate(slots, 8, 40)


def test_client_refuses_plain_http(monkeypatch):
    def handler(request):
        raise AssertionError("must not be sent")

    with make_client(handler, monkeypatch) as client, pytest.raises(ValueError, match="https"):
        client.get("http://data.sec.gov/submissions/CIK0000200406.json")


def test_client_rate_limit_holds_across_clients(monkeypatch, slots):
    arrivals = []

    def handler(request):
        arrivals.append(time.time())
        return httpx.Response(200, json={})

    with (
        make_client(handler, monkeypatch, max_per_second=20) as one,
        make_client(handler, monkeypatch, max_per_second=20) as two,
    ):
        threads = [
            threading.Thread(target=lambda c=c: [c.get("https://data.sec.gov/x") for _ in range(6)])
            for c in (one, two)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert_within_rate(slots, 20, 12)
    assert_sent_at_or_after_the_slots(arrivals, slots)


def test_client_rate_limit_holds_across_processes(tmp_path):
    script = (
        "import time, httpx\n"
        "from ledgerlens.edgar.client import EdgarClient\n"
        "reserve = EdgarClient._reserve_slot\n"
        "def record(self):\n"
        "    slot = reserve(self); print('slot', slot, flush=True); return slot\n"
        "EdgarClient._reserve_slot = record\n"
        "c = EdgarClient(max_per_second=20, transport=httpx.MockTransport(\n"
        "    lambda r: print('arrival', time.time(), flush=True) or httpx.Response(200)))\n"
        "for _ in range(8):\n"
        "    c.get('https://data.sec.gov/x')\n"
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "SEC_USER_AGENT": "TestAgent test@example.invalid",
        "RAW_DIR": str(tmp_path / "data" / "raw"),
    }
    runs = [
        subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, text=True)
        for _ in range(3)
    ]
    lines = [line.split() for p in runs for line in p.communicate()[0].splitlines()]
    assert all(p.returncode == 0 for p in runs)
    slots = [float(t) for kind, t in lines if kind == "slot"]
    arrivals = [float(t) for kind, t in lines if kind == "arrival"]
    assert_within_rate(slots, 20, 24)
    assert len(arrivals) == 24
    assert_sent_at_or_after_the_slots(arrivals, slots)


def test_a_stale_rate_file_does_not_block(tmp_path, monkeypatch):
    rate_file = tmp_path / "data" / "edgar-rate-limit"
    rate_file.parent.mkdir(parents=True)
    ahead = time.time() + 86_400
    # A clock that was set forward, then back; the file says it was written in the future.
    # Also what a crash in the middle of a write, or an older format, leaves behind.
    inf = f"inf {time.time()!r}"
    for content in (f"{ahead!r} {ahead!r}", repr(ahead), "garbage", "", "nan 0", inf):
        rate_file.write_text(content)
        started = time.monotonic()
        with make_client(lambda r: httpx.Response(200, json={}), monkeypatch) as client:
            client.get("https://data.sec.gov/x")
        assert time.monotonic() - started < 2, content


def test_a_slot_written_just_now_is_kept_however_far_ahead_it_is(tmp_path, monkeypatch):
    rate_file = tmp_path / "data" / "edgar-rate-limit"
    rate_file.parent.mkdir(parents=True)
    now = time.time()
    rate_file.write_text(f"{now + 30!r} {now - 0.5!r}")  # a queue 30 seconds deep
    with make_client(lambda r: httpx.Response(200, json={}), monkeypatch, max_per_second=8) as c:
        assert c._reserve_slot() == pytest.approx(now + 30 + 1 / 8)


def test_fixtures_hold_no_request_headers():
    for path in FIXTURES.glob("*"):
        assert "user-agent" not in path.read_text().lower(), path
    json.loads((FIXTURES / "company_tickers.json").read_text())


# Answers with status 200 that are not what was asked for

BLOCK_PAGE = b"<html><body>Your request rate threshold exceeded. Undeclared automated tool.</body>"
NOT_AN_INDEX = b"<html><body><h1>Maintenance</h1></body></html>"
NO_EXHIBITS = b"""<html><body><table class="tableFile" summary="Document Format Files">
<tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th><th>Size</th></tr>
<tr><td>1</td><td>8-K</td><td><a href="/Archives/x/jnj-20261013.htm">jnj-20261013.htm</a></td>
<td>8-K</td><td>10</td></tr></table></body></html>"""


def test_block_page_detection_ignores_case_and_large_pages():
    assert is_block_page(BLOCK_PAGE) and is_block_page(BLOCK_PAGE.upper())
    assert not is_block_page(b"<html>a filing</html>")
    assert not is_block_page(BLOCK_PAGE + b" " * 20_000)


def test_a_block_page_instead_of_an_index_page_stops_the_search():
    client = FakeEdgar(answers={INDEX_8KA: BLOCK_PAGE})
    with pytest.raises(Blocked, match="block page") as blocked:
        find_all("200406", date(2025, 1, 1), client=client)
    kept = {d.filing_ref for d in blocked.value.found.documents}
    assert "0000200406-26-000189" in kept and "0000200406-25-000007" not in kept


@pytest.mark.parametrize("page", [NOT_AN_INDEX, b"", b"  \n"])
def test_a_page_without_the_file_table_fails_that_filing(page):
    found = find_all("200406", date(2026, 1, 1), client=FakeEdgar(answers={INDEX_8K: page}))
    (accession,) = found.failed
    assert accession == "0000200406-26-000189"
    assert found.failed[accession].startswith("index page: ")
    assert "0000200406-26-000189" not in {d.filing_ref for d in found.documents}


def test_an_index_page_without_exhibits_is_normal():
    found = find_all("200406", date(2026, 1, 1), client=FakeEdgar(answers={INDEX_8K: NO_EXHIBITS}))
    assert found.failed == {}
    assert [d.doc_type for d in found.documents if d.filing_ref == "0000200406-26-000189"] == [
        "8-K"
    ]


def test_a_block_page_instead_of_json_stops_with_a_clear_error():
    for url in (JNJ, JNJ_PAGE):
        client = FakeEdgar(answers={url: BLOCK_PAGE})
        with pytest.raises(Blocked, match="block page"):
            find_all("200406", date(2018, 1, 1), client=client)
    with pytest.raises(Blocked):
        get_json(FakeEdgar(answers={JNJ: BLOCK_PAGE}), JNJ)


def test_something_else_instead_of_json_is_a_clear_error():
    with pytest.raises(ValueError, match="did not answer with JSON"):
        get_json(FakeEdgar(answers={JNJ: NOT_AN_INDEX}), JNJ)

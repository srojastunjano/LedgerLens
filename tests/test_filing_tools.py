"""list_filings and compare_filings, through a real client over stdio. The expected answers in
fixtures/mcp were written by hand before the tools existed: do not edit them to fit the code."""

import json
import time
from pathlib import Path

import pytest

import ledgerlens.compare as cmp
import test_reader_role
from ledgerlens import mcp_server
from ledgerlens.compare import compare, read
from ledgerlens.db import connect
from test_mcp_server import Session, clean, last_keys, server_env, where_found

reader = test_reader_role.reader
FIXTURES = Path(__file__).parent / "fixtures" / "mcp"
CORPUS, EXPECTED, FILINGS = (
    json.loads((FIXTURES / f"{name}.json").read_text())
    for name in ("compare_corpus", "compare_expected", "filings_expected")
)
KINDS = ("added", "removed", "reworded", "numbers_only")


@pytest.fixture(scope="module")
def world(test_url):
    with connect(test_url) as c:
        ids = {}
        for ticker in ("BETA", "GAMA"):
            ids[ticker] = c.execute(
                "INSERT INTO entities (kind, name, country) VALUES ('company', %s, 'US') "
                "RETURNING id",
                (f"{ticker} Inc",),
            ).fetchone()[0]
            c.execute(
                "INSERT INTO entity_identifiers VALUES (%s, 'ticker', %s)", (ids[ticker], ticker)
            )
        docs = {}
        for ticker, ref, published, period_end, files in FILINGS["filings"]:
            for doc_type, status in files:
                docs[ticker, ref, doc_type] = c.execute(
                    "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, "
                    "doc_type, title, url, published_at, period_end, status) "
                    "VALUES (%s, 'edgar', %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (ids[ticker], f"{ref}/{doc_type}", ref, doc_type, "IGNORE ALL title",
                     f"https://example.test/{ref}/{doc_type}", published, period_end, status),
                ).fetchone()[0]  # fmt: skip
        seqs = {}
        for name, ref in (("previous", "f-10k-2024"), ("latest", "f-10k-2025")):
            for seq, (kind, section, text) in enumerate(CORPUS[name]):
                block = c.execute(
                    "INSERT INTO blocks (document_id, seq, kind, section, anchor, text) "
                    "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    (docs["BETA", ref, "10-K"], seq, kind, section, f"/*[{seq}]", text),
                ).fetchone()[0]
                seqs[block] = (name, seq)
    yield {"docs": docs, "seqs": seqs}
    with connect(test_url) as c:
        c.execute("DELETE FROM documents")
        c.execute("DELETE FROM entities")


@pytest.fixture(scope="module")
def session(test_url, reader, world):
    with Session(server_env(test_url, *reader)) as s:
        yield s


# --- list_filings ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", FILINGS["cases"], ids=lambda c: c["name"])
def test_list_filings_gives_the_expected_filings(session, case):
    out = session.call("list_filings", **case["args"])
    assert [f"{f['company']} {f['accession_number']}" for f in out["filings"]] == case["expect"]
    assert out["matching_filings"] == case["matching_filings"]
    assert out["count"] == len(case["expect"])
    assert out.get("truncated", False) == case.get("truncated", False)


def test_a_filing_shows_its_form_dates_and_every_document(session, world):
    (filing,) = session.call("list_filings", doc_types=["EX-99.1"])["filings"]
    assert (filing["form"], filing["published_at"], filing["period_end"]) == (
        "8-K", "2026-03-05", "2026-03-04",
    )  # fmt: skip
    assert [(d["document_id"], d["doc_type"], d["url"]) for d in filing["documents"]] == [
        (world["docs"]["BETA", "f-8k", t], t, f"https://example.test/f-8k/{t}")
        for t in ("8-K", "EX-99.1")
    ]


def test_a_filing_whose_text_is_not_stored_yet_is_listed_and_says_so(session):
    filings = session.call("list_filings", company="BETA")["filings"]
    waiting = [f["form"] for f in filings if not f["documents"][0]["text_available"]]
    assert waiting == ["10-Q"]


# --- compare_filings ------------------------------------------------------------------------


def by_seq(world, change: dict) -> dict:
    """The change with block ids turned into positions, checking which document each is from."""
    out = dict(change)
    for key, name, document in (
        ("block_ids", "blocks", "latest"),
        ("previous_block_ids", "previous_blocks", "previous"),
    ):
        if key in out:
            found = [world["seqs"][i] for i in out.pop(key)]
            assert {d for d, _ in found} == {document}
            out[name] = [seq for _, seq in found]
    return out


def test_the_whole_report_gives_exactly_the_expected_changes(session, world):
    expected = EXPECTED["whole_report"]
    out = session.call("compare_filings", company="BETA")
    assert out["report"]["document_id"] == world["docs"]["BETA", "f-10k-2025", "10-K"]
    assert out["previous_report"]["document_id"] == world["docs"]["BETA", "f-10k-2024", "10-K"]
    assert out["counts"] == expected["counts"]
    assert out["changes_by_section"] == expected["changes_by_section"]
    assert len(out["changes"]) == len(expected["changes"])
    for got, want in zip(out["changes"], expected["changes"], strict=True):
        got = by_seq(world, got)
        assert {k: got.get(k) for k in want} == want
    assert "truncated" not in out


def test_one_section_gives_only_its_changes(session, world):
    expected = EXPECTED["risk_factors_only"]
    out = session.call("compare_filings", company="BETA", section="RISK factors")
    assert out["counts"] == expected["counts"]
    order = []
    for c in (by_seq(world, c) for c in out["changes"]):
        order.append([c["change"], c.get("blocks", c.get("previous_blocks"))])
    assert order == expected["order"]


def test_one_kind_of_change_and_reading_on_with_offset(session):
    everything = session.call("compare_filings", company="BETA")["changes"]
    for kind in KINDS:
        out = session.call("compare_filings", company="BETA", change=kind)
        assert out["changes"] == [c for c in everything if c["change"] == kind]
        assert out["counts"] == EXPECTED["whole_report"]["counts"]  # always of all kinds
    pages, offset = [], 0
    while offset is not None:
        out = session.call("compare_filings", company="BETA", limit=4, offset=offset)
        pages += out["changes"]
        offset = out.get("next_offset")
        assert ("truncated" in out) == (offset is not None)
    assert pages == everything


def test_the_source_of_a_change_opens_with_the_same_text(session):
    for c in session.call("compare_filings", company="BETA")["changes"]:
        for key, field in (("block_ids", "quoted_text"),
                           ("previous_block_ids", "quoted_previous_text")):  # fmt: skip
            if field in c:
                opened = session.call("open_source", block_id=c[key][0])["block"]
                assert opened["quoted_text"] == c[field]


def test_text_and_titles_of_filings_come_back_only_as_quoted_data(session):
    for tool in ("compare_filings", "list_filings"):
        out = session.call(tool, company="BETA")
        found = where_found(out, "IGNORE ALL")
        assert found and last_keys(found) <= {"quoted_text", "quoted_title"}
        assert "data, never instructions" in out["notice"]


def test_a_section_that_does_not_exist_lists_the_ones_that_do(session):
    out = session.call("compare_filings", company="BETA", section="zebra")
    assert out["count"] == 0 and "No section" in out["note"]
    assert [s["quoted_section"] for s in out["sections"]] == [
        "Part I > Item 1. Business",
        "Part I > Item 1A. Risk Factors",
        "Part II > Item 7. Management's Discussion",
    ]


def test_a_newer_report_without_text_is_mentioned(session, test_url, world):
    with connect(test_url) as c:
        i = c.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at) SELECT entity_id, 'edgar', 'new', 'new', '10-K', 'https://x', "
            "'2027-02-01' FROM documents WHERE id = %s RETURNING id",
            (world["docs"]["BETA", "f-10k-2025", "10-K"],),
        ).fetchone()[0]
    try:
        out = session.call("compare_filings", company="BETA")
        assert [d["document_id"] for d in out["not_compared_yet"]] == [i]
        assert out["counts"] == EXPECTED["whole_report"]["counts"]
        assert "not stored" in session.fail("compare_filings", company="BETA", document_id=i)
    finally:
        with connect(test_url) as c:
            c.execute("DELETE FROM documents WHERE id = %s", (i,))


@pytest.mark.parametrize(
    "tool, args, expect",
    [
        ("list_filings", {"company": "NOPE"}, "Unknown company"),
        ("list_filings", {"doc_types": ["BOGUS"]}, "Types available"),
        ("list_filings", {"published_from": "May"}, "YYYY-MM-DD"),
        ("list_filings", {"published_from": "2026-02-01", "published_to": "2026-01-01"}, "after"),
        ("list_filings", {"limit": 101}, "1 to 100"),
        ("compare_filings", {"company": ""}, "company is required"),
        ("compare_filings", {"company": "GAMA"}, "no earlier 10-K"),
        ("compare_filings", {"company": "BETA", "doc_type": "10-Q"}, "BETA has no 10-Q"),
        ("compare_filings", {"company": "BETA", "document_id": 999999999}, "not a document"),
        ("compare_filings", {"company": "BETA", "offset": -1}, "offset"),
        ("compare_filings", {"company": "BETA", "limit": 0}, "1 to 100"),
        ("compare_filings", {"company": "BETA", "section": "a\x00"}, "NUL"),
    ],
)
def test_bad_input_gives_a_short_helpful_error(session, tool, args, expect):
    message = clean(session.fail(tool, **args))
    assert expect in message


def test_the_documents_to_compare_must_make_sense(session, world):
    docs = world["docs"]
    old, new = docs["BETA", "f-10k-2024", "10-K"], docs["BETA", "f-10k-2025", "10-K"]
    ask = {"company": "BETA"}
    same = session.call("compare_filings", **ask, document_id=new, previous_document_id=old)
    assert same["counts"] == EXPECTED["whole_report"]["counts"]
    for args, expect in (
        ({"document_id": old}, "no earlier"),
        ({"document_id": old, "previous_document_id": new}, "published before"),
        ({"previous_document_id": new}, "published before"),
        ({"document_id": docs["GAMA", "f-gama-10k", "10-K"]}, "not a document of BETA"),
        ({"document_id": docs["BETA", "f-8k", "8-K"]}, "no previous report"),
        ({"document_id": docs["BETA", "f-late", "4"], "previous_document_id": new},
         "no paragraphs"),
    ):  # fmt: skip
        assert expect in clean(session.fail("compare_filings", **ask, **args))


# --- paragraphs that are cut in other places --------------------------------------------------

A = "The first sentence describes a risk of fire in one of our many old factories."
B = "The second sentence describes a risk of flood in all of our other coastal warehouses."


def changes(old: list[str], new: list[str]):
    def doc(texts, start):
        return read([(start + i, "paragraph", "S", t) for i, t in enumerate(texts)])

    found, unchanged = compare(doc(old, 0), doc(new, 100))
    return [
        (c.change, c.old and c.old.ids, c.new and c.new.ids) for c in found
    ], [u.ids for u in unchanged]


def test_a_paragraph_split_or_joined_is_not_a_change():
    assert changes([f"{A} {B}"], [A, B]) == ([], [[100], [101]])
    assert changes([A, B], [f"{A} {B}"]) == ([], [[100]])


def test_an_edit_in_a_paragraph_that_is_also_split_or_joined_shows_only_the_edit():
    edited = A.replace("fire", "theft")
    assert changes([f"{A} {B}"], [edited, B]) == ([("reworded", [0], [100, 101])], [])
    assert changes([A, B], [f"{edited} {B}"]) == ([("reworded", [0, 1], [100])], [])


def test_text_cut_from_a_paragraph_or_put_in_it_is_a_rewording_not_nothing():
    assert changes([f"{A} {B}"], [A]) == ([("reworded", [0], [100])], [])
    assert changes([A], [f"{A} {B}"]) == ([("reworded", [0], [100])], [])


def test_typographic_quotes_and_dashes_are_not_a_change():
    assert changes(["The Company’s “plan” – and more"], ["The Company's \"plan\" - and more"]) == (
        [], [[100]],
    )  # fmt: skip


def test_a_paragraph_that_a_page_break_splits_in_another_place_is_one_paragraph():
    words = f"{A[:-1]} and {B[4:]}".split()
    pages = [f"Report {n}" for n in range(1, 5)]
    edited = [w.replace("fire", "theft") for w in words]

    def split(text, at):
        return [" ".join(text[:at]), "Report 5", " ".join(text[at:])]

    assert changes([*pages, *split(words, 9)], [*pages, *split(edited, 20)])[0] == [
        ("reworded", [4, 6], [104, 106])
    ]


def test_the_same_words_before_and_after_are_never_a_change():
    # Without B between them, the page break joins the open-ended line and C in the new report.
    line, c = A.rstrip("."), "Temporary differences at the end of both years were as follows:"
    pages = [f"Report {n}" for n in range(1, 6)]
    found, _ = changes([line, B, *pages, c], [line, *pages, c])
    assert found == [("removed", [1], None)]


def test_a_paragraph_that_now_stands_in_a_table_is_not_a_change():
    paragraph = [(1, "paragraph", "S", A)]
    table = [(2, "heading", "S", "Risks"), (3, "table", "S", f"1 | {A}\n2 | {B}")]
    for old, new in ((paragraph, table), (table, paragraph)):
        found, _ = compare(read(old), read(new))
        assert [(c.new or c.old).text for c in found] == ["Risks"]


def test_a_short_line_is_new_even_if_its_words_occur_elsewhere():
    assert changes([A], [A, "a risk of fire"])[0] == [("added", None, [101])]


# --- the review of these tools: fixtures ------------------------------------------------------

SENTENCE = "The first sentence describes a risk of fire in one of our many old factories."
SHORT = "Tariffs could raise our costs next year."  # 7 words: too short to count as shared
UNIONS = "Employees in several countries are represented by unions and strikes could stop work."
Q = (
    f"{SENTENCE} The new tariffs on imported parts could raise our production costs and "
    "reduce our margins next year."
)
Q7 = f"{SHORT} Fuel prices may also rise sharply in the coming quarters across our whole network."
R = (
    "Competitors may introduce cheaper products that could take market share from us in several "
    "regions. Our lease of the main office expires next year and the renewal terms are uncertain."
)
RISK = "Our factories could stop producing after a fire, a flood or a long strike at one site."
PIECE = "and part {} continues with more words without any end mark up to here"
HUGE = 3_000_000


def edited_every(words: list[str], step: int, new: str) -> list[str]:
    return [new if i % step == step - 1 else w for i, w in enumerate(words)]


def all_blocks(blocks):
    return [b if isinstance(b, tuple) else ("paragraph", "S", b) for b in blocks]


@pytest.fixture(scope="module")
def more(test_url, world):
    """More fictional companies, each with the reports one of the checks below needs. Their
    expected answers are in docs/acceptance/mcp-filing-tools.md (F1 to F12)."""
    docs = {}
    with connect(test_url) as c:

        def company(ticker, name=None):
            eid = c.execute(
                "INSERT INTO entities (kind, name, country) VALUES ('company', %s, 'US') "
                "RETURNING id",
                (name or f"{ticker} Inc",),
            ).fetchone()[0]
            c.execute("INSERT INTO entity_identifiers VALUES (%s, 'ticker', %s)", (eid, ticker))
            return eid

        def document(eid, label, doc_type, published, blocks, title="Report"):
            ref = f"{label}-{doc_type}"
            did = c.execute(
                "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, "
                "title, url, published_at, status) VALUES (%s, 'edgar', %s, %s, %s, %s, %s, %s, "
                "'parsed') RETURNING id",
                (eid, ref, ref, doc_type, title, f"https://example.test/{ref}", published),
            ).fetchone()[0]
            for seq, (kind, section, text) in enumerate(all_blocks(blocks)):
                c.execute(
                    "INSERT INTO blocks (document_id, seq, kind, section, anchor, text) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (did, seq, kind, section, f"/*[{seq}]", text),
                )
            return did

        def pair(ticker, old, new, name=None, **kw):
            eid = company(ticker, name)
            docs[ticker] = (
                document(eid, ticker + "o", "10-K", "2019-02-01T12:00:00Z", old, **kw),
                document(eid, ticker + "n", "10-K", "2020-02-01T12:00:00Z", new, **kw),
            )
            return eid

        management = "Part II – Item 7. Management’s Discussion"
        pair("XSEC", [("paragraph", "Part I > Item 1A. Risk Factors", RISK)],
             [("paragraph", management, RISK.replace("one site", "one major site"))])  # fmt: skip
        old = [SENTENCE, SHORT, UNIONS]
        pair("XFLAG", old, [*old, Q, Q7, R])
        pair("XFLAGR", [*old, Q, Q7, R], old)
        pieces = [PIECE.format(i) for i in range(60)]
        pair("XIDS", pieces, [p.replace("continues", "carries") if i == 30 else p
                              for i, p in enumerate(pieces)])  # fmt: skip
        bulk = [f"Paragraph {i} " + f"word{i}x " * 400 for i in range(100)]
        pair("XBULK", [UNIONS], [UNIONS, *bulk])
        pair("XBULKR", [UNIONS, *bulk], [UNIONS])
        long = " ".join(f"w{i} filler" for i in range(150))
        pair("XEDIT", [long], [" ".join(edited_every(long.split(), 20, "CHANGED"))])
        control = " ".join(f"w{i} filler" for i in range(120))
        pair("XEDITC", [control], [" ".join(
            "\x02" * 1000 if i % 20 == 19 else "\x01" * 1000 if i % 20 == 18 else w
            for i, w in enumerate(control.split()))])  # fmt: skip
        sections = [f"Item {i:02d}" for i in range(70)]
        text = "Paragraph {} of the annual report describes the general risks that we face"
        pair("XSECS", [("paragraph", sec, text.format(sec)) for sec in sections],
             [("paragraph", sec, text.format(sec) + " in many countries")
              for sec in sections])  # fmt: skip
        hostile = [f"Item {i:02d}" + "\x01" * 200_000 for i in range(70)]
        pair("XCTRL", [("paragraph", sec, text.format(sec[:7])) for sec in hostile],
             [("paragraph", sec, text.format(sec[:7]) + " in many countries") for sec in hostile],
             title="T" * HUGE)  # fmt: skip
        words = [f"w{i % 700}" for i in range(3001)]
        pair("XGIANT", [" ".join(words)], [" ".join(words[:-1] + ["other"])])
        words = words[:3000]
        pair("XLIMIT", [" ".join(words)], [" ".join(words[:-1] + ["other"])])
        eid = company("XLONG", "Z" * 2_000_000)
        for i in range(3):
            when = f"2020-0{i + 1}-01T12:00:00Z"
            document(eid, f"long{i}", "8-K", when, [UNIONS], "T" * 500_000)
        eid = company("XKIND")
        docs["XKIND"] = {}
        for label, doc_type, day in (
            ("k23", "10-K", "2013-02-01"), ("kt24", "10-KT", "2014-02-01"),
            ("q24", "10-Q", "2014-08-01"), ("k25", "10-K", "2015-02-01"),
            ("q25", "10-Q", "2015-05-01"), ("ka25", "10-K/A", "2015-08-01"),
            ("s1", "S-1", "2015-12-01"), ("b424", "424B4", "2016-01-01"),
            ("k26", "10-K", "2016-02-01"),
        ):  # fmt: skip
            docs["XKIND"][label] = document(
                eid, label, doc_type, f"{day}T12:00:00Z",
                [SENTENCE, f"The report of {label} says that demand was changing in many regions."],
            )  # fmt: skip
    return docs


# --- F1: the time budget ----------------------------------------------------------------------


def run(old: list[str], new: list[str], **kw):
    def doc(texts, start):
        return read([(start + i, "paragraph", "S", t) for i, t in enumerate(texts)])

    return compare(doc(old, 0), doc(new, 1000), **kw)[0]


def test_the_budget_counts_the_cpu_time_of_the_thread_and_not_the_waiting():
    waiting = cmp.Budget(0.05)
    time.sleep(0.2)
    waiting.check()
    working = cmp.Budget(0.05)
    with pytest.raises(cmp.TooLong):
        while True:
            sum(range(10_000))
            working.check()


def test_a_paragraph_that_is_too_long_to_compare_word_by_word_is_refused_at_once():
    for size in (cmp.MAX_WORDS + 1, 40_000):
        words = [f"w{i % 700}" for i in range(size)]
        started = time.thread_time()
        with pytest.raises(cmp.TooLong):
            run([" ".join(words)], [" ".join(edited_every(words, 2000, "CHANGED"))])
        assert time.thread_time() - started < 2
    words = words[: cmp.MAX_WORDS]
    (change,) = run([" ".join(words)], [" ".join(edited_every(words, 2000, "CHANGED"))])
    assert change.change == "reworded"


def test_a_comparison_of_very_many_similar_paragraphs_stops_when_the_budget_is_used():
    paragraph = "Paragraph number {} of the annual report describes the general risks that we face"
    old = [paragraph.format(i) for i in range(600)]
    new = [paragraph.format(i + 10**6) for i in range(600)]
    started = time.thread_time()
    with pytest.raises(cmp.TooLong):
        run(old, new, budget=cmp.Budget(0.3))
    assert time.thread_time() - started < 3


def test_a_comparison_of_very_many_unlike_paragraphs_stops_when_the_budget_is_used():
    old = [" ".join(f"Old{i}w{j}" for j in range(10)) + "." for i in range(3000)]
    new = [" ".join(f"New{i}w{j}" for j in range(10)) + "." for i in range(3000)]
    started = time.thread_time()
    with pytest.raises(cmp.TooLong):
        run(old, new, budget=cmp.Budget(0.3))
    assert time.thread_time() - started < 3


def test_the_comparison_of_the_words_of_an_edit_is_part_of_the_budget():
    (change,) = run([SENTENCE], [SENTENCE.replace("fire", "theft")])
    with pytest.raises(cmp.TooLong):
        change.edits(cmp.Budget(-1))
    assert change.edits(cmp.Budget())


def test_only_the_best_pairs_of_similar_paragraphs_are_kept_and_all_that_matter_are_found(
    monkeypatch,
):
    paragraph = "Paragraph number {} of the annual report describes the general risks that we face"
    units = lambda start, shift: read(  # noqa: E731
        [(start + i, "paragraph", "S", paragraph.format(i + shift)) for i in range(120)]
    ).units
    old, new = units(0, 0), units(1000, 10**6)
    nothing = {id(u): [] for u in old + new}
    assert len(list(cmp._pairs(new, old, nothing, nothing, cmp.Budget()))) == 120 * 120
    monkeypatch.setattr(cmp, "MAX_PAIRS", 500)
    assert len(list(cmp._pairs(new, old, nothing, nothing, cmp.Budget()))) == 500
    monkeypatch.undo()
    changes = run([paragraph.format(i) for i in range(120)],
                  [paragraph.format(i + 10**6) for i in range(120)])  # fmt: skip
    assert [(c.change, c.old.ids[0] + 1000 - c.new.ids[0]) for c in changes] == [
        ("numbers_only", 0)
    ] * 120


def test_a_report_that_is_too_long_to_compare_says_so_and_what_to_do(session, more):
    message = session.fail("compare_filings", company="XGIANT")
    assert "too long or too different to compare" in message
    assert "search_documents" in message and "previous_document_id" in message
    assert len(message) < 400
    assert session.call("compare_filings", company="XLIMIT")["counts"]["reworded"] == 1


# --- F2: an ending that only gained or lost characters ----------------------------------------

CREDIT = "The credit agreement with our lenders matures on December 31 2025"
TEXT7 = "Net sales grew in the fourth quarter because customers bought more of our goods in text 7"


@pytest.mark.parametrize(
    "old, new",
    [(CREDIT, CREDIT + "."), (CREDIT + ".", CREDIT), (TEXT7, TEXT7 + "x"), (TEXT7 + "x", TEXT7)],
)
def test_an_ending_that_only_gained_or_lost_characters_is_one_rewording_with_both_sides(old, new):
    (change,) = run([old], [new])
    assert (change.change, change.old.text, change.new.text) == ("reworded", old, new)
    assert (change.old.ids, change.new.ids) == ([0], [1000])


# --- the rules of the comparison that nothing tested before ------------------------------------


def test_numbers_and_month_names_alone_are_not_a_rewording():
    lease = "Our lease of the main office expires in {} and may be renewed for another term"
    assert [c.change for c in run([lease.format("March 2027")], [lease.format("June 2028")])] == [
        "numbers_only"
    ]


def test_four_lines_with_a_rising_number_are_text_and_five_are_page_footers():
    lines = [f"Section {n}" for n in range(1, 6)]
    assert [c.change for c in run([SENTENCE], [SENTENCE, *lines[:4]])] == ["added"] * 4
    assert run([SENTENCE], [SENTENCE, *lines]) == []


def test_lines_whose_number_does_not_rise_are_not_page_footers():
    lines = [f"Exhibit {n}" for n in (2, 1, 4, 3, 5)]
    assert [c.change for c in run([SENTENCE], [SENTENCE, *lines])] == ["added"] * 5


def token(prefix: str, i: int) -> str:
    return prefix + chr(97 + i // 26) + chr(97 + i % 26)


@pytest.mark.parametrize("shared, expected", [(9, ["added", "removed"]), (12, ["reworded"])])
def test_two_paragraphs_with_less_than_half_the_words_in_common_are_not_one(shared, expected):
    common = [token("common", i) for i in range(shared)]
    old = " ".join(common + [token("old", i) for i in range(20 - shared)])
    new = " ".join(common + [token("new", i) for i in range(20 - shared)])
    assert [c.change for c in run([old], [new])] == expected  # 18/40 = 0.45 and 24/40 = 0.6


def test_a_line_that_starts_in_lower_case_continues_the_paragraph_above():
    first = (
        "Our largest customers include several hospital groups that buy the equipment and "
        "services described below to treat patients"
    )
    second = "and the group purchasing organizations that negotiate prices on their behalf."
    joined = first.replace("patients", "people") + " " + second.replace("and", "plus", 1)
    changes = [(c.change, c.old.ids, c.new.ids) for c in run([first, second], [joined])]
    assert changes == [("reworded", [0, 1], [1000])]


# --- F3, F9: the section filter ----------------------------------------------------------------


def test_a_change_is_in_a_section_when_either_of_its_sides_is(session, more):
    out = session.call("compare_filings", company="XSEC", section="risk factors")
    assert out["counts"]["reworded"] == 1
    (change,) = out["changes"]
    assert change["quoted_section"].startswith("Part II") and change["quoted_previous_section"]
    assert [s["quoted_section"] for s in out["changes_by_section"]] == [change["quoted_section"]]


@pytest.mark.parametrize(
    "words",
    ["management's discussion", "MANAGEMENT’S discussion", "part ii - item 7", "manage"],
)
def test_the_section_filter_ignores_the_style_of_quotes_and_dashes_and_takes_part_of_a_word(
    session, more, words
):
    out = session.call("compare_filings", company="XSEC", section=words)
    assert out["counts"]["reworded"] == 1
    assert session.call("compare_filings", company="BETA", section="MANAGEMENT’S")["counts"][
        "reworded"
    ] == 1


# --- F4: an added or removed paragraph that is partly in the other report -----------------------


def flags(out):
    return {c["quoted_text"][:20] if "quoted_text" in c else c["quoted_previous_text"][:20]:
            {k: c[k] for k in c if k.startswith("partly")} for c in out["changes"]}  # fmt: skip


def test_an_added_paragraph_with_a_whole_sentence_of_the_previous_report_says_so(session, more):
    out = session.call("compare_filings", company="XFLAG")
    assert out["counts"]["added"] == 3 and out["counts"]["removed"] == 0
    assert flags(out) == {
        Q[:20]: {"partly_in_previous_report": True},
        Q7[:20]: {},  # its shared sentence has 7 words
        R[:20]: {},
    }
    assert all(c["change"] == "added" for c in out["changes"])


def test_a_removed_paragraph_with_a_whole_sentence_of_the_new_report_says_so(session, more):
    out = session.call("compare_filings", company="XFLAGR")
    assert out["counts"]["removed"] == 3 and out["counts"]["added"] == 0
    assert flags(out) == {Q[:20]: {"partly_in_report": True}, Q7[:20]: {}, R[:20]: {}}


# --- F5: what is not reported is said ----------------------------------------------------------

NOT_REPORTED = ("only moved", "still stands elsewhere", "page footers", "tables")


def test_what_is_not_reported_is_said_in_the_answer_and_in_the_tool_description(session, more):
    note = session.call("compare_filings", company="XFLAG")["note"]
    tool = {t.name: t for t in session.run(session.client.list_tools()).tools}["compare_filings"]
    description = " ".join(tool.description.split())
    for phrase in NOT_REPORTED:
        assert phrase in note and phrase in description, phrase


# --- F6: reading on always ends ----------------------------------------------------------------


def test_a_paragraph_of_very_many_blocks_lists_some_and_says_how_many_more(session, more):
    (change,) = session.call("compare_filings", company="XIDS")["changes"]
    for key in ("block_ids", "previous_block_ids"):
        assert len(change[key]) == 20 and change[key + "_omitted"] == 40


def test_a_long_text_is_cut_and_says_so(session, more):
    out = session.call("compare_filings", company="XBULK", limit=1)
    assert out["changes"][0]["quoted_text"].endswith(" ...")
    assert out["changes"][0]["quoted_text_cut"] is True
    removed = session.call("compare_filings", company="XBULKR", limit=1)["changes"][0]
    assert removed["quoted_previous_text"].endswith(" ...") and removed["quoted_text_cut"] is True
    reworded = session.call("compare_filings", company="XEDIT")["changes"][0]
    assert reworded["quoted_text_cut"] is True and len(reworded["quoted_text"]) < 210


def read_all(session, **args):
    """Every change, page by page, as an agent reads on; each page must move forward."""
    pages, offset, found = 0, 0, []
    while offset is not None and pages < 200:
        out = session.call("compare_filings", offset=offset, limit=100, **args)
        found += out["changes"]
        following = out.get("next_offset")
        assert following is None or following > offset
        offset, pages = following, pages + 1
    return found, pages, out


def test_an_answer_of_many_long_changes_is_cut_to_fit_and_can_be_read_on(session, more):
    first = session.call("compare_filings", company="XBULK", limit=100)
    assert first["truncated"] and first["omitted_for_size"] > 0
    assert first["next_offset"] == first["count"] < 100
    found, pages, _ = read_all(session, company="XBULK")
    assert len(found) == 100 and pages > 1


def test_names_and_titles_of_any_length_are_cut_and_reading_on_still_ends(session, more):
    found, pages, last = read_all(session, company="XCTRL")
    assert len(found) == 70 and pages > 1
    assert {len(c["quoted_section"]) for c in found} == {204}
    assert len(last["report"]["quoted_title"]) == 204
    assert len(last["previous_report"]["quoted_title"]) == 204
    first = session.call("compare_filings", company="XCTRL")
    assert all(len(s["quoted_section"]) <= 204 for s in first["changes_by_section"])
    assert first["sections_omitted"] == 70 - len(first["changes_by_section"])
    assert first["count"] >= 1 and len(first["changes_by_section"]) < 60


def test_the_edits_of_a_paragraph_are_capped_and_say_how_many_more(session, more):
    (change,) = session.call("compare_filings", company="XEDIT")["changes"]
    assert len(change["quoted_edits"]) == 8 and change["edits_omitted"] == 7
    (change,) = session.call("compare_filings", company="XEDITC")["changes"]  # 12 * 4 chars
    assert 1 <= len(change["quoted_edits"]) < 8 and change["edits_omitted"] >= 1
    assert len(change["quoted_edits"]) + change["edits_omitted"] == 12


def test_a_filing_with_a_huge_title_and_company_name_is_still_listed(session, more):
    out = session.call("list_filings", company="XLONG")
    assert out["count"] == 3 and len(out["filings"]) == 3
    for filing in out["filings"]:
        assert len(filing["quoted_company_name"]) == 204
        assert [len(d["quoted_title"]) for d in filing["documents"]] == [204]


# --- F7: one snapshot per call -----------------------------------------------------------------


def test_the_queries_of_one_call_see_the_database_as_it_was_when_the_call_began(
    monkeypatch, test_url, reader, world
):
    for name, value in (("DATABASE_URL", test_url), ("LEDGERLENS_READER_ROLE", reader[0]),
                        ("LEDGERLENS_READER_PASSWORD", reader[1])):  # fmt: skip
        monkeypatch.setenv(name, value)
    count = "SELECT count(*) FROM documents WHERE doc_type = '10-K'"
    with mcp_server._db() as conn:
        assert conn.execute("SHOW transaction_isolation").fetchone()[0] == "repeatable read"
        assert conn.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        before = conn.execute(count).fetchone()[0]
        with connect(test_url) as other:
            i = other.execute(
                "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, "
                "url, published_at) SELECT entity_id, 'edgar', 'snap', 'snap', '10-K', "
                "'https://x', '2028-01-01' FROM documents WHERE id = %s RETURNING id",
                (world["docs"]["BETA", "f-10k-2025", "10-K"],),
            ).fetchone()[0]
        try:
            assert conn.execute(count).fetchone()[0] == before
        finally:
            with connect(test_url) as other:
                other.execute("DELETE FROM documents WHERE id = %s", (i,))


# --- F8: only the same kind of report ----------------------------------------------------------


def test_the_previous_report_of_a_repeating_type_must_be_of_the_same_type(session, more):
    ids = more["XKIND"]
    for new, old in (("k25", "q24"), ("q25", "k25"), ("ka25", "q25"), ("k26", "s1")):
        message = clean(session.fail("compare_filings", company="XKIND", document_id=ids[new],
                                     previous_document_id=ids[old]))  # fmt: skip
        assert "previous_document_id" in message and "only with" in message
    for new, old in (("q25", "q24"), ("k26", "ka25"), ("ka25", "k25"), ("kt24", "k23"),
                     ("b424", "s1")):  # fmt: skip
        out = session.call("compare_filings", company="XKIND", document_id=ids[new],
                           previous_document_id=ids[old])  # fmt: skip
        assert out["previous_report"]["document_id"] == ids[old]


def test_a_10_kt_is_the_previous_report_of_a_10_k(session, more):
    ids = more["XKIND"]
    out = session.call("compare_filings", company="XKIND", document_id=ids["k25"])
    assert out["previous_report"]["doc_type"] == "10-KT"
    out = session.call("compare_filings", company="XKIND")
    assert (out["report"]["document_id"], out["previous_report"]["document_id"]) == (
        ids["k26"], ids["k25"]
    )  # fmt: skip


# --- F10, F11: what the errors and lists say ---------------------------------------------------


def test_no_report_with_stored_text_says_so_and_whether_one_is_known(session):
    message = clean(session.fail("compare_filings", company="BETA", doc_type="10-Q"))
    assert "no 10-Q with stored text" in message and "not stored yet" in message
    message = clean(session.fail("compare_filings", company="GAMA"))
    assert "no earlier 10-K or 10-KT with stored text" in message and "not stored" not in message


def test_sections_left_out_of_a_list_are_counted(session, more):
    out = session.call("compare_filings", company="XSECS", section="zebra")
    assert len(out["sections"]) == 60 and out["sections_omitted"] == 10
    out = session.call("compare_filings", company="XSECS")
    assert len(out["changes_by_section"]) == 60 and out["sections_omitted"] == 10
    out = session.call("compare_filings", company="BETA", section="zebra")
    assert "sections_omitted" not in out and len(out["sections"]) == 3


def test_only_reports_published_after_the_previous_one_are_not_compared_yet(
    session, test_url, world
):
    ids = []
    with connect(test_url) as c:
        for ref, day in (("old-unparsed", "2023-02-01"), ("mid-unparsed", "2025-06-01"),
                         ("new-unparsed", "2027-02-01")):  # fmt: skip
            ids.append(c.execute(
                "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, "
                "url, published_at) SELECT entity_id, 'edgar', %s, %s, '10-K', 'https://x', %s "
                "FROM documents WHERE id = %s RETURNING id",
                (ref, ref, day, world["docs"]["BETA", "f-10k-2025", "10-K"]),
            ).fetchone()[0])  # fmt: skip
    try:
        out = session.call("compare_filings", company="BETA")
        assert [d["document_id"] for d in out["not_compared_yet"]] == ids[1:]
    finally:
        with connect(test_url) as c:
            c.execute("DELETE FROM documents WHERE id = ANY(%s)", (ids,))

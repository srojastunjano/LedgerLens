"""list_filings and compare_filings, through a real client over stdio. The expected answers in
fixtures/mcp were written by hand before the tools existed: do not edit them to fit the code."""

import json
import random
import re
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
        assert len(pages) < 20, "reading on does not end"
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


def test_the_same_words_with_other_cell_borders_are_not_a_change():
    assert changes(["Segment | North | South"], ["Segment North South"]) == ([], [[100]])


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
MDA = [
    "Net sales increased in the year because customers bought more of our known products.",
    "Operating income was higher than in the year before because our factories made more units.",
    "The cash we hold is enough to pay the debts that fall due in the next twelve months.",
]
MDA_NEW = "The board approved a plan to build a new factory in the south that opens in two years."
CURLY = "The Company’s “plan” — see section 5 — depends on factories and one site in the south."
QUOTES_OLD = ("The Company’s “plan” depends on our factories and one risk of fire in the "
              "Company’s south region of the country.")
QUOTES_NEW = ("The Company's \"plan\" depends on our factories and one risk of theft in the "
              "Company's south region of the country.")
FIRST = "Net sales grew in the fourth quarter because customers bought many more of our goods"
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

        def document(eid, label, doc_type, published, blocks, title="Report", status="parsed",
                     filing=None, period_end=None):  # fmt: skip
            ref = f"{label}-{doc_type}"
            did = c.execute(
                "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, "
                "title, url, published_at, period_end, status) VALUES (%s, 'edgar', %s, %s, %s, "
                "%s, %s, %s, %s, %s) RETURNING id",
                (eid, ref, filing or ref, doc_type, title, f"https://example.test/{ref}",
                 published, period_end, status),
            ).fetchone()[0]  # fmt: skip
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
        def exhibit_report(ticker, old_body, new_body, old_exhibit, new_exhibit, status="parsed"):
            """Two 10-K whose exhibits (type, blocks) are in the same filing as the report."""
            eid = company(ticker)
            docs[ticker] = {}
            for name, year, body, exhibit in (("old", 2019, old_body, old_exhibit),
                                              ("new", 2020, new_body, new_exhibit)):  # fmt: skip
                when, label = f"{year}-02-01T12:00:00Z", f"{ticker}{name}"
                docs[ticker][name] = document(eid, label, "10-K", when, body)
                if exhibit:
                    docs[ticker][f"ex_{name}"] = document(
                        eid, label, exhibit[0], when, exhibit[1], filing=f"{label}-10-K",
                        status=status if name == "new" else "parsed",
                    )  # fmt: skip
            return eid

        new_ex = [MDA[0], MDA[1].replace("higher", "lower").replace("more", "fewer"), MDA_NEW]
        eid = exhibit_report("XEX", [SENTENCE], [SENTENCE], ("EX-13.1", MDA), ("EX-13", new_ex))
        document(eid, "XEXnew", "EX-99.1", "2020-02-01T12:00:00Z", [UNIONS],
                 filing="XEXnew-10-K")  # an exhibit of the same filing that is not an EX-13
        document(company("XEXB"), "XEXB", "EX-13", "2020-02-01T12:00:00Z", [UNIONS],
                 filing="XEXnew-10-K")  # another company with the same filing_ref
        exhibit_report("XEX2", [SENTENCE, MDA[0]], [SENTENCE], None, ("EX-13", [MDA[0]]))
        exhibit_report("XEX3", [SENTENCE], [SENTENCE], None, ("EX-13", []), status="queued")
        eid = exhibit_report("XEXW", [SENTENCE, MDA[0]], [SENTENCE], None, ("EX-13", [MDA[0]]))
        document(eid, "XEXWq", "10-K", "2021-02-01T12:00:00Z", [], status="queued")
        eid = exhibit_report("XEXN", [SENTENCE], [SENTENCE], None, ("EX-13", MDA))
        for n in range(1, 12):  # twelve exhibits 13 in all, in the new filing
            document(eid, f"XEXNnew{n}", f"EX-13.{n}", "2020-02-01T12:00:00Z", MDA,
                     filing="XEXNnew-10-K")  # fmt: skip
        eid = company("XAMEND")
        docs["XAMEND"] = {}
        for label, doc_type, day in (
            ("a17", "10-K/A", "2018-06-01"), ("k18", "10-K", "2019-02-01"),
            ("k19", "10-K", "2020-02-01"), ("q19a", "10-Q/A", "2020-04-01"),
            ("b00", "10-K/A", "2019-02-01"),  # of the time of the previous report: not after it
            *((f"b{n:02d}", "10-K/A", f"2020-03-{n:02d}") for n in range(1, 13)),
        ):  # fmt: skip
            docs["XAMEND"][label] = document(eid, label, doc_type, f"{day}T12:00:00Z", [SENTENCE])
        words = [f"w{i}" for i in range(2800)]
        changed = (words[:3] + ["new1", "new2", "new3"] + words[6:700]  # a short edit
                   + [f"x{i}" for i in range(600)] + words[1300:1900]  # 600 words replaced
                   + words[2500:2600] + [f"y{i}" for i in range(600)] + words[2600:])  # fmt: skip
        pair("XCUT", [" ".join(words)], [" ".join(changed)])  # 600 words gone, 600 put in
        eid = pair("XALL", [UNIONS], [UNIONS, *bulk])
        for label, doc_type, year in (("XALLo", "EX-13.1", 2019), ("XALLn", "EX-13", 2020)):
            document(eid, label + "x", doc_type, f"{year}-02-01T12:00:00Z", [MDA[0]],
                     filing=f"{label}-10-K")  # fmt: skip
        for n in range(12):
            document(eid, f"XALLq{n}", "10-K", f"2021-0{1 + n % 9}-01T12:00:00Z", [],
                     status="queued")  # fmt: skip
            document(eid, f"XALLa{n}", "10-K/A", f"2020-03-{1 + n:02d}T12:00:00Z", [UNIONS])
        # list_filings: a filing whose documents differ, and two with the same time
        eid = company("XLIST")
        for ref, doc_type, when, period, status in (
            ("0000001-a", "EX-10.1", "2020-03-10T01:00:00Z", "2020-06-30", "parsed"),
            ("0000001-a", "S-1", "2020-03-09T10:00:00Z", "2020-03-31", "downloaded"),
            ("0000002-b", "8-K", "2020-03-10T01:00:00Z", None, "failed"),
            ("0000003-c", "8-K", "2020-06-01T02:30:00Z", None, "parsed"),
        ):  # fmt: skip
            document(eid, f"XLIST{ref}", doc_type, when, [], status=status, filing=ref,
                     period_end=period)  # fmt: skip
        c.execute("UPDATE documents SET fetched_at = '2027-01-05T00:00:00Z' WHERE entity_id = %s",
                  (eid,))  # fmt: skip
        eid = company("XLIST2")
        document(eid, "XLIST2", "8-K", "2020-03-10T01:00:00Z", [])
        c.execute("UPDATE documents SET fetched_at = '2027-02-07T00:00:00Z' WHERE entity_id = %s",
                  (eid,))  # fmt: skip
        # compare_filings: the details of what is compared and how it is told
        three = "Part I > Item 1A. Risk Factors > Supply risks"
        pair("XSEC3", [("paragraph", three, RISK)],
             [("paragraph", three, RISK.replace("one", "a"))])  # fmt: skip
        for size in (20, 21):
            pieces = [PIECE.format(i) for i in range(size)]
            pair(f"XIDS{size}", pieces, [p.replace("continues", "carries") if i == 10 else p
                                         for i, p in enumerate(pieces)])  # fmt: skip
        control = " ".join(f"w{i} filler" for i in range(60))
        pair("XEDITC6", [control], [" ".join(
            "\x02" * 1000 if i % 20 == 19 else "\x01" * 1000 if i % 20 == 18 else w
            for i, w in enumerate(control.split()))])  # fmt: skip
        pair("XQUOTE", [UNIONS], [UNIONS, CURLY])
        pair("XQUOTE2", [QUOTES_OLD], [QUOTES_NEW])
        before, after = FIRST.replace("goods", "products"), "in every region and we expect more."
        pair("XFACT", [("paragraph", "S", f"{FIRST} {after}")],
             [("paragraph", "S", before), ("fact", "S", "1,200"),
              ("paragraph", "S", after)])  # fmt: skip
        eid = company("XTIE")
        days = ("2019-02-01", "2019-02-01", "2020-02-01")
        docs["XTIE"] = [document(eid, f"XTIE{n}", "10-K", f"{day}T12:00:00Z", [SENTENCE])
                        for n, day in enumerate(days)]  # fmt: skip
        eid = company("XKT")
        for label, doc_type, day in (("kt0", "10-K", "2013-02-01"), ("kt1", "10-KT", "2014-02-01")):
            document(eid, label, doc_type, f"{day}T12:00:00Z", [SENTENCE])
        eid = company("XAMEND2")
        docs["XAMEND2"] = {}
        for label, status, day in (
            ("w_same", "queued", "2019-02-01"), ("w_q", "queued", "2021-02-01"),
            ("w_d", "downloaded", "2021-03-01"), ("w_f", "failed", "2021-04-01"),
        ):  # fmt: skip
            docs["XAMEND2"][label] = document(eid, label, "10-K", f"{day}T12:00:00Z", [],
                                              status=status)  # fmt: skip
        for label, day in (("k18", "2019-02-01"), ("k19", "2020-02-01")):
            docs["XAMEND2"][label] = document(eid, label, "10-K", f"{day}T12:00:00Z", [SENTENCE])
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


def test_a_year_or_a_repeated_number_among_the_page_numbers_does_not_hide_them():
    pages = [str(n) for n in (1, 2, 3, 4, 5, 5, 6, 7, 8, 2022, 2021, 9, 10)]
    assert [c.change for c in run([SENTENCE], [SENTENCE, *pages])] == ["added"] * 2
    assert [c.new.text for c in run([SENTENCE], [SENTENCE, *pages])] == ["2022", "2021"]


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
        assert "between these two" in out["warning"] and "Newer reports" in out["warning"]
    finally:
        with connect(test_url) as c:
            c.execute("DELETE FROM documents WHERE id = ANY(%s)", (ids,))


# --- F13 to F16: an EX-13 in the same filing as the report -------------------------------------


def exhibits(out):
    return sorted(
        (e["belongs_to"], e["document_id"], e["doc_type"], e["text_available"])
        for e in out["exhibits_not_compared"]
    )


def test_an_ex_13_of_the_compared_filings_is_listed_and_the_warning_says_how_to_compare_it(
    session, more
):
    ids = more["XEX"]
    out = session.call("compare_filings", company="XEX")
    assert exhibits(out) == [
        ("previous_report", ids["ex_old"], "EX-13.1", True),
        ("report", ids["ex_new"], "EX-13", True),
    ]  # not the EX-99.1 of the filing, nor the EX-13 of another company with the same reference
    warning = out["warning"]
    assert "not compared" in warning
    assert f"document_id={ids['ex_new']}" in warning
    assert f"previous_document_id={ids['ex_old']}" in warning
    assert "exhibits_not_compared" not in session.call("compare_filings", company="BETA")


def test_when_only_one_filing_has_an_ex_13_its_paragraphs_may_only_have_moved(session, more):
    ids = more["XEX2"]
    out = session.call("compare_filings", company="XEX2")
    assert exhibits(out) == [("report", ids["ex_new"], "EX-13", True)]
    (change,) = out["changes"]
    assert (change["change"], change["quoted_previous_text"]) == ("removed", MDA[0])
    warning = out["warning"].lower()
    assert "only one of the two reports" in warning and "moved" in warning


def test_at_most_ten_exhibits_of_a_filing_are_listed(session, more):
    out = session.call("compare_filings", company="XEXN")
    listed = out["exhibits_not_compared"]
    assert len(listed) == 10 and {e["belongs_to"] for e in listed} == {"report"}
    assert [e["doc_type"] for e in listed] == sorted(e["doc_type"] for e in listed)
    assert "give their ids" not in out["warning"]  # only one report has exhibits: nothing to pair


def test_two_ex_13_can_be_compared_with_each_other(session, more):
    ids = more["XEX"]
    out = session.call(
        "compare_filings", company="XEX", document_id=ids["ex_new"],
        previous_document_id=ids["ex_old"],
    )  # fmt: skip
    assert out["counts"] == {"added": 1, "removed": 1, "reworded": 1, "numbers_only": 0,
                             "unchanged": 1}  # fmt: skip
    assert [c["change"] for c in out["changes"]] == ["added", "removed", "reworded"]
    assert "exhibits_not_compared" not in out and "warning" not in out


def test_an_ex_13_whose_text_is_not_stored_is_listed_and_not_promised_as_comparable(
    session, more
):
    ids = more["XEX3"]
    out = session.call("compare_filings", company="XEX3")
    assert exhibits(out) == [("report", ids["ex_new"], "EX-13", False)]
    assert "not stored yet" in out["warning"] and "giving" not in out["warning"]


def test_the_warning_about_newer_reports_not_stored_survives_the_one_about_the_ex_13(
    session, more
):
    out = session.call("compare_filings", company="XEXW")
    assert len(out["not_compared_yet"]) == 1 and len(out["exhibits_not_compared"]) == 1
    warning = out["warning"]
    assert "Newer reports" in warning and "EX-13" in warning
    assert warning.index("Newer reports") < warning.index("EX-13")


# --- F21: amendments ---------------------------------------------------------------------------


def test_an_amendment_published_after_the_previous_report_is_listed_unless_it_is_compared(
    session, more
):
    ids = more["XKIND"]
    out = session.call("compare_filings", company="XKIND")
    assert out["amendments_not_compared"] == [
        {"document_id": ids["ka25"], "doc_type": "10-K/A", "published_at": "2015-08-01"}
    ]
    assert "amendment" in out["warning"] and "document_id" in out["warning"]
    out = session.call("compare_filings", company="XKIND", document_id=ids["k26"],
                       previous_document_id=ids["ka25"])  # fmt: skip
    assert "amendments_not_compared" not in out and "warning" not in out
    out = session.call("compare_filings", company="XKIND", document_id=ids["ka25"],
                       previous_document_id=ids["k25"])  # fmt: skip
    assert "amendments_not_compared" not in out


def test_at_most_ten_amendments_are_listed_oldest_first_and_only_of_the_same_type(session, more):
    ids = more["XAMEND"]  # a 10-K/A before the previous 10-K and a 10-Q/A are not listed
    out = session.call("compare_filings", company="XAMEND")
    assert [a["document_id"] for a in out["amendments_not_compared"]] == [
        ids[f"b{n:02d}"] for n in range(1, 11)
    ]


# --- F22: an edit that was cut -----------------------------------------------------------------


def test_an_edit_longer_than_the_limit_says_it_was_cut_and_a_short_one_does_not(session, more):
    out = session.call("compare_filings", company="XCUT")
    assert "quoted_edit_cut" in out["note"] and "open_source" in out["note"]
    (change,) = out["changes"]
    short, replaced, gone, put_in = change["quoted_edits"]
    assert "quoted_edit_cut" not in short and not short["quoted_before"].endswith("...")
    assert all(e["quoted_edit_cut"] is True for e in (replaced, gone, put_in))
    assert all(replaced[k].endswith(" ...") and len(replaced[k]) < 410
               for k in ("quoted_before", "quoted_after"))  # fmt: skip
    assert gone["quoted_before"].endswith(" ...") and not gone["quoted_after"].endswith("...")
    assert put_in["quoted_after"].endswith(" ...") and not put_in["quoted_before"].endswith("...")
    (whole,) = session.call("compare_filings", company="XEDIT")["changes"]
    assert all("quoted_edit_cut" not in e for e in whole["quoted_edits"])


# --- F20: tables hold text -----------------------------------------------------------------------


def test_the_note_and_the_description_say_that_tables_hold_text_and_where_to_find_it(
    session, more
):
    note = session.call("compare_filings", company="XFLAG")["note"]
    tool = {t.name: t for t in session.run(session.client.list_tools()).tools}["compare_filings"]
    description = " ".join(tool.description.split())
    (said,) = re.findall(r"tables, which hold text[^)]*\)", note)
    assert said in description
    assert "search_documents finds their text" in said and "get_figures" in said
    assert "use get_figures for numbers" not in note + description


# --- F23: the new fields fit ---------------------------------------------------------------------


def test_with_every_new_field_the_answer_fits_and_reading_on_moves_forward(session, more):
    offset, pages, found = 0, 0, []
    while offset is not None and pages < 50:
        out = session.call("compare_filings", company="XALL", offset=offset, limit=100)
        assert len(out["exhibits_not_compared"]) == 2
        assert len(out["amendments_not_compared"]) == len(out["not_compared_yet"]) == 10
        found, following, pages = found + out["changes"], out.get("next_offset"), pages + 1
        assert following is None or following > offset
        offset = following
    assert len(found) == 100 and pages > 1


# --- F18: no transaction is open while the comparison is computed -------------------------------


def test_no_transaction_is_open_while_the_comparison_is_computed(
    monkeypatch, test_url, reader, world
):
    for name, value in (("DATABASE_URL", test_url), ("LEDGERLENS_READER_ROLE", reader[0]),
                        ("LEDGERLENS_READER_PASSWORD", reader[1])):  # fmt: skip
        monkeypatch.setenv(name, value)

    def idle() -> int:
        with connect(test_url) as other:
            return other.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE usename = %s "
                "AND state LIKE 'idle in transaction%%'",
                (reader[0],),
            ).fetchone()[0]

    with mcp_server._db() as conn:
        conn.execute("SELECT 1")
        assert idle() == 1  # the check can see an open transaction
    seen, budgets = [], []
    change = mcp_server._change

    def watching_change(*args, **kwargs):  # the edits of a change are part of the budget too
        budgets.append(args[2])
        return change(*args, **kwargs)

    monkeypatch.setattr(mcp_server, "_change", watching_change)

    def watching(real, at):
        def wrapper(*args, **kwargs):
            seen.append(idle())
            budgets.append(args[at])
            return real(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(mcp_server, "read", watching(mcp_server.read, 1))
    monkeypatch.setattr(mcp_server, "compare", watching(mcp_server.compare, 2))
    out = json.loads(mcp_server.compare_filings(company="BETA"))
    assert out["counts"] == EXPECTED["whole_report"]["counts"]
    assert seen == [0, 0, 0]  # reading the two reports, and comparing them
    assert len({id(b) for b in budgets}) == 1 and len(budgets) > 3  # one budget for the call
    assert budgets[0].end - time.thread_time() <= 10  # of 10 s of CPU


# --- F17: every stage of the comparison is inside the time budget -------------------------------


def timed(old: list[str], new: list[str], seconds: float):
    """compare() of two lists of paragraphs with a budget that starts after they are read:
    (what happened, CPU seconds it took)."""
    docs = [read([(start + i, "paragraph", "S", t) for i, t in enumerate(texts)])
            for texts, start in ((old, 0), (new, 10**6))]  # fmt: skip
    started = time.thread_time()
    try:
        compare(*docs, budget=cmp.Budget(seconds))
        outcome = "answered"
    except cmp.TooLong:
        outcome = "refused"
    return outcome, time.thread_time() - started


def test_a_text_that_repeats_few_words_is_refused_when_the_budget_is_used_up():
    intro = "Intro paragraph that stays the same in both reports of this company ok."
    outcome, seconds = timed([intro, "x " * 1500], [intro, "x y " * 750], 1)  # 24 s unchecked
    assert (outcome, seconds < 3) == ("refused", True)


def test_blocks_joined_into_one_paragraph_are_read_in_time_proportional_to_their_number():
    blocks = [(i, "paragraph", "S", " ".join(f"w{i}{c}" for c in "abcdefghij"))
              for i in range(3000)]  # fmt: skip
    started = time.thread_time()
    (unit,) = read(blocks).units
    assert time.thread_time() - started < 1  # 16 s when each block rebuilds the paragraph
    assert unit.ids == list(range(3000)) and len(unit.words) == 30_000
    with pytest.raises(cmp.TooLong):
        read(blocks, cmp.Budget(-1))


WORDS = ("risk company operations products customers regulatory financial results market "
         "competition supply chain demand pricing litigation patent clinical trial approval "
         "sales growth cost inflation tax interest currency liquidity credit").split()  # fmt: skip


def sentences(n: int, start: int = 0) -> list[str]:
    rng = random.Random(start)
    return [" ".join(f"{rng.choice(WORDS)}{rng.randrange(40)}" for _ in range(12)) + "."
            for _ in range(n)]  # fmt: skip


class Counting(cmp.Budget):
    """A budget that counts its checks and never runs out."""

    def __init__(self):
        super().__init__()
        self.checks = 0

    def check(self):
        self.checks += 1


@pytest.mark.parametrize(
    "stage, old, new, at_least",
    [
        ("blocks read", sentences(600), [], 600),
        ("page lines", sentences(600), [], 1200),
        ("units inside a changed one", sentences(40),
         [f"{a} {b} extra." for a, b in zip(sentences(40)[::2], sentences(40)[1::2], strict=True)],
         800),
        ("parts taken out of a changed one", sentences(300),
         [" ".join(sentences(300)) + " extra."], 900),
        ("sentences of an added paragraph", sentences(30, 1), [" ".join(sentences(300, 2))], 300),
    ],
)  # fmt: skip
def test_every_stage_of_the_comparison_checks_the_budget_as_often_as_it_has_work(
    stage, old, new, at_least
):
    budget = Counting()
    if stage in ("blocks read", "page lines"):
        read([(i, "paragraph", "S", t) for i, t in enumerate(old)], budget)
    else:
        docs = [read([(start + i, "paragraph", "S", t) for i, t in enumerate(texts)])
                for texts, start in ((old, 0), (new, 10**6))]  # fmt: skip
        try:
            compare(*docs, budget=budget)
        except cmp.TooLong:
            pass
    assert budget.checks >= at_least, stage


# --- F1: a part of a changed paragraph starts at a word or after a hyphen -----------------------

SEE = "See the section titled Industry Market and Other Data for a description of our figures."
BREAK = "17 Institute for Human Data Science, Global Medicine Use Trends 2026, February 2026."


def test_a_footnote_number_that_ends_in_the_number_of_another_is_numbers_only_not_a_part():
    old = ["1 " + SEE, UNIONS, A, "6 " + SEE]  # in the new report, 11 stands where 6 stood
    new = [UNIONS, A, "11 " + SEE]
    # footnote 1 is gone: "1 See ..." is not in "11 See ...", which starts with its number
    assert changes(old, new) == (
        [("removed", [0], None), ("numbers_only", [3], [102])], [[100], [101]]
    )  # fmt: skip


def test_a_paragraph_that_starts_inside_a_number_of_the_other_report_is_not_unchanged():
    customers = "million customers in many countries use our products every single day."
    assert changes([f"112 {customers}"], [f"12 {customers}"]) == (
        [("numbers_only", [0], [100])], []
    )  # fmt: skip


def test_a_heading_that_a_paragraph_only_cites_is_not_an_unchanged_part_of_it():
    note = "Note 1: Summary of Significant Accounting Policies and Implementation of New Standard"
    risk = "As a global company, we face foreign currency risk exposure from fluctuating rates"
    old = [(0, "paragraph", "S", f"{risk}. It may hurt us."), (1, "heading", "S", note)]
    new = [(100, "paragraph", "S", f"{risk}, as described in {note}. It may hurt us a lot."),
           (101, "heading", "S", note + "s")]  # fmt: skip
    found, _ = compare(read(old), read(new))
    assert [(c.change, c.old.ids, c.new.ids) for c in found] == [
        ("reworded", [0], [100]), ("reworded", [1], [101])
    ]  # not the heading, with the paragraph, as the old text of the paragraph


def test_a_paragraph_that_a_page_break_splits_inside_a_hyphenated_word_is_one_paragraph():
    first = (
        "Advances in the general capabilities of our models, together with our new hardware "
        "standard, now allow it to operate lab equipment such as microscopes, liquid handlers, "
        "and off-the-"
    )
    rest = "shelf robotic arms. We believe that compounding capabilities will continue to grow."
    old = [first.replace("now allow", "allow") + rest]
    assert changes(old, [first, BREAK, rest]) == (
        [("added", None, [101]), ("reworded", [0], [100, 102])], [],
    )  # fmt: skip


def test_a_bullet_sign_glued_to_a_paragraph_does_not_hide_the_text_cut_from_it():
    assert changes([f"•{A} {B}"], [A]) == ([("reworded", [0], [100])], [])


# --- list_filings: what a filing shows and in which order ---------------------------------------


def test_a_listed_filing_has_its_main_document_first_and_the_time_of_its_newest_document(
    session, more
):
    out = session.call("list_filings", company="XLIST")
    assert [(f["accession_number"], f["published_at"]) for f in out["filings"]] == [
        ("0000003-c", "2020-06-01"), ("0000002-b", "2020-03-10"), ("0000001-a", "2020-03-10"),
    ]  # the same time: the later accession first  # fmt: skip
    a = out["filings"][2]  # an S-1 posted a day before its exhibit, which has another period
    assert (a["form"], a["period_end"]) == ("S-1", "2020-03-31")
    assert [(d["doc_type"], d["text_available"]) for d in a["documents"]] == [
        ("S-1", False), ("EX-10.1", True),
    ]  # fmt: skip
    assert [d["text_available"] for d in out["filings"][1]["documents"]] == [False]  # failed


def test_the_newest_fetch_time_is_the_one_of_the_company_asked_for(session, more):
    def fetched(**args):
        return session.call("list_filings", **args)["newest_document_fetched_at"]

    assert fetched(company="XLIST").startswith("2027-01-05")
    assert fetched(company="XLIST2").startswith("2027-02-07")
    assert fetched().startswith("2027-02-07")


def test_a_list_cut_by_its_limit_says_how_to_narrow_it_and_one_day_is_a_range(session, more):
    out = session.call("list_filings", company="XLIST", limit=1)
    assert out["truncated"] is True and "date range" in out["how_to_narrow"]
    day = {"company": "XLIST", "published_from": "2020-06-01", "published_to": "2020-06-01"}
    assert [f["accession_number"] for f in session.call("list_filings", **day)["filings"]] == [
        "0000003-c"
    ]


def test_the_dates_of_the_filter_are_utc_whatever_the_time_zone_of_the_server(
    test_url, reader, more
):
    env = server_env(test_url, *reader, PGTZ="America/New_York")  # 22:30 on May 31 there
    with Session(env) as ny:
        ask = {"company": "XLIST", "published_from": "2020-06-01", "published_to": "2020-06-01"}
        assert [f["accession_number"] for f in ny.call("list_filings", **ask)["filings"]] == [
            "0000003-c"
        ]
        ask = {"company": "XLIST", "published_from": "2020-05-31", "published_to": "2020-05-31"}
        assert ny.call("list_filings", **ask)["count"] == 0


# --- compare_filings: what is compared and how it is told ---------------------------------------


def test_the_latest_report_of_a_kind_may_be_a_10_kt_and_the_latest_of_equal_time_is_the_last(
    session, more
):
    out = session.call("compare_filings", company="XKT")
    assert (out["report"]["doc_type"], out["previous_report"]["doc_type"]) == ("10-KT", "10-K")
    out = session.call("compare_filings", company="XTIE")
    assert out["previous_report"]["document_id"] == more["XTIE"][1]


def test_asking_for_a_10_kt_gives_a_10_kt_as_the_latest_report_not_the_newest_10_k(session, more):
    ids = more["XKIND"]
    out = session.call("compare_filings", company="XKIND", doc_type="10-KT")
    assert (out["report"]["document_id"], out["previous_report"]["document_id"]) == (
        ids["kt24"], ids["k23"]
    )  # fmt: skip


def test_reports_without_stored_text_are_listed_only_when_newer_than_the_previous_report(
    session, more
):
    ids = more["XAMEND2"]
    out = session.call("compare_filings", company="XAMEND2")
    assert [d["document_id"] for d in out["not_compared_yet"]] == [
        ids["w_q"], ids["w_d"], ids["w_f"]
    ]  # fmt: skip  (not w_same, of the time of the previous report; downloaded and failed count)
    assert "not stored yet" in clean(
        session.fail("compare_filings", company="XAMEND2", document_id=ids["w_d"])
    )


def test_a_report_of_another_company_is_refused_naming_the_argument(session, world):
    docs = world["docs"]
    other = docs["GAMA", "f-gama-10k", "10-K"]
    first = clean(session.fail("compare_filings", company="BETA", document_id=other))
    second = clean(session.fail("compare_filings", company="BETA", previous_document_id=other))
    assert re.search(r"(?<!previous_)document_id is not a document of BETA", first)
    assert "previous_document_id is not a document of BETA" in second


def test_the_sections_listed_when_none_matches_are_those_of_the_new_report(session, more):
    out = session.call("compare_filings", company="XSEC", section="zebra")
    assert [s["quoted_section"] for s in out["sections"]] == [
        "Part II – Item 7. Management’s Discussion"
    ]


def test_a_section_is_told_by_its_two_top_levels(session, more):
    out = session.call("compare_filings", company="XSEC3")
    assert [s["quoted_section"] for s in out["changes_by_section"]] == [
        "Part I > Item 1A. Risk Factors"
    ]


def test_a_limit_is_the_size_of_a_page_and_block_ids_left_out_are_counted(session, more):
    out = session.call("compare_filings", company="BETA", limit=3)
    assert out["count"] == len(out["changes"]) == 3 and out["next_offset"] == 3
    for size, omitted in ((20, None), (21, 1)):
        (change,) = session.call("compare_filings", company=f"XIDS{size}")["changes"]
        for key in ("block_ids", "previous_block_ids"):
            assert (len(change[key]), change.get(key + "_omitted")) == (20, omitted)


def test_edits_dropped_to_fit_are_counted_even_when_fewer_than_the_most_shown(session, more):
    (change,) = session.call("compare_filings", company="XEDITC6")["changes"]
    assert len(change["quoted_edits"]) + change["edits_omitted"] == 6
    assert 1 <= len(change["quoted_edits"]) < 6


def test_the_words_of_a_paragraph_are_quoted_as_the_filing_has_them(session, more):
    (change,) = session.call("compare_filings", company="XQUOTE")["changes"]
    assert change["quoted_text"] == CURLY
    (change,) = session.call("compare_filings", company="XQUOTE2")["changes"]
    assert change["quoted_edits"] == [
        {"quoted_before": "factories and one risk of fire in the Company’s south region",
         "quoted_after": "factories and one risk of theft in the Company's south region"}
    ]  # one edit: the style of quotes is not a change  # fmt: skip


def test_a_tagged_fact_inside_a_paragraph_does_not_stop_its_two_halves_from_being_one(
    session, more
):
    (change,) = session.call("compare_filings", company="XFACT")["changes"]
    assert change["change"] == "reworded" and len(change["block_ids"]) == 2


def test_the_sections_of_an_answer_are_dropped_until_it_fits():
    sections = [{"quoted_section": "S" * 200} for _ in range(200)]
    payload = {"sections": sections, "changes": []}
    fitted = mcp_server._fit_sections(payload, "sections", 200)
    assert len(mcp_server._dump(fitted)) <= mcp_server.MAX_RESPONSE_CHARS - 400
    assert fitted["sections_omitted"] == 200 - len(fitted["sections"]) > 0
    assert len(mcp_server._dump({"sections": sections[:5], "changes": []})) < 2000


def test_reading_on_with_next_offset_always_ends(session):
    offset, seen = 0, []
    while offset is not None:
        assert len(seen) < 20, "next_offset does not move forward"
        seen.append(offset)
        offset = session.call("compare_filings", company="BETA", limit=4, offset=offset).get(
            "next_offset"
        )
    assert seen == [0, 4]


# --- the rules of the comparison, at their limits -----------------------------------------------


def test_the_budget_is_ten_seconds_of_cpu_and_the_limit_itself_is_allowed(monkeypatch):
    now = [50.0]
    monkeypatch.setattr(cmp.time, "thread_time", lambda: now[0])
    for make, limit in ((cmp.Budget, 10), (lambda: cmp.Budget(2), 2)):
        now[0] = 50.0
        budget = make()
        now[0] = 50.0 + limit
        budget.check()
        now[0] += 0.01
        with pytest.raises(cmp.TooLong):
            budget.check()


def words(prefix: str, n: int) -> str:
    return " ".join(token(prefix, i) for i in range(n))


FILLER = words("filler", 30)


def test_a_text_of_eight_words_inside_another_paragraph_is_not_new_but_seven_words_are():
    eight, seven = words("eight", 8), words("seven", 7)
    assert changes([f"{eight} {FILLER}"], [eight]) == ([("reworded", [0], [100])], [])
    assert changes([f"{seven} {FILLER}"], [seven]) == (
        [("added", None, [100]), ("removed", [0], None)], []
    )  # fmt: skip


@pytest.mark.parametrize("size, joined", [(8, True), (7, False)])
def test_a_line_goes_on_in_the_next_one_only_when_it_has_eight_words(size, joined):
    text = read([(0, "paragraph", "S", words("a", size)), (1, "paragraph", "S", "and so on")])
    assert [u.ids for u in text.units] == ([[0, 1]] if joined else [[0], [1]])


@pytest.mark.parametrize(
    "end, joined",
    [("", True), (",", True), (":", False), (";", False), (".", False), ('."', False),
     ("?", False), ("!", False)],
)  # fmt: skip
def test_a_line_that_ends_like_a_sentence_is_not_continued_by_the_next_one(end, joined):
    text = read([(0, "paragraph", "S", words("a", 9) + end), (1, "paragraph", "S", "and so on")])
    assert [u.ids for u in text.units] == ([[0, 1]] if joined else [[0], [1]])


def test_a_paragraph_that_a_page_break_splits_is_one_even_when_the_next_part_starts_in_capitals():
    footers = [(i, "paragraph", "S", f"Report {i + 1}") for i in range(4)]
    blocks = [*footers, (4, "paragraph", "S", words("a", 9)), (5, "paragraph", "S", "Report 5"),
              (6, "paragraph", "S", "The rest of it goes on.")]  # fmt: skip
    assert [u.ids for u in read(blocks).units] == [[4, 6]]


def test_a_joined_paragraph_has_the_section_and_the_place_of_its_first_block():
    blocks = [(0, "paragraph", "Item A", words("a", 9)), (1, "paragraph", "Item B", "and two"),
              (2, "paragraph", "Item C", "and three"),
              (3, "paragraph", "Item D", "A complete paragraph, with words in it.")]  # fmt: skip
    (joined, other) = read(blocks).units
    assert (joined.ids, joined.section) == ([0, 1, 2], "Item A")
    found, _ = compare(read([(9, "paragraph", "S", SENTENCE)]), read(blocks))
    assert [c.new.ids for c in found if c.new] == [[0, 1, 2], [3]]


@pytest.mark.parametrize(
    "lines, footers",
    [([f"Page {n}" for n in range(1001, 1006)], True),
     ([f"Page {n}" for n in range(10001, 10006)], False),
     ([f"{words('w', 7)} {n}" for n in range(1, 6)], True),
     ([f"{words('w', 8)} {n}" for n in range(1, 6)], False),
     (["Page 3"] * 5, False)],
)  # fmt: skip
def test_only_short_lines_ending_in_a_rising_page_number_are_page_footers(lines, footers):
    assert (run([SENTENCE], [SENTENCE, *lines]) == []) is footers


def test_two_paragraphs_with_exactly_half_the_words_in_common_are_one():
    old = f"{words('common', 10)} {words('old', 10)}"
    new = f"{words('common', 10)} {words('new', 10)}"
    assert [c.change for c in run([old], [new])] == ["reworded"]
    inside = words("c", 5)  # a quarter of the 20 words of both together, standing in the other
    assert [c.change for c in run([f"{words('x', 10)} {inside}"], [inside])] == ["reworded"]


def change_words(text: str, *places: int) -> str:
    return " ".join("changed" if i in places else w for i, w in enumerate(text.split()))


def test_the_most_similar_paragraphs_are_paired_first_and_a_paragraph_pairs_only_once(
    monkeypatch,
):
    p1, p2 = words("one", 24) + ".", words("two", 24) + "."
    close_1, close_2 = change_words(p1, 3), change_words(p2, 3)
    far_1 = change_words(p1, 3, 7, 11)  # also like p1, but less than close_1
    expected = [("added", None, [100]), ("reworded", [0], [101]), ("reworded", [1], [102])]
    assert changes([p1, p2], [far_1, close_1, close_2])[0] == expected
    monkeypatch.setattr(cmp, "MAX_PAIRS", 2)  # the two best are kept, not the two worst
    assert changes([p1, p2], [far_1, close_1, close_2])[0] == expected


def test_the_words_of_an_unchanged_part_are_left_out_when_a_paragraph_is_paired():
    kept, edited = words("kept", 40) + ".", words("old", 20) + "."
    new = f"{kept} {change_words(edited, 3)}"
    assert changes([kept, edited], [new]) == ([("reworded", [0, 1], [100])], [])


def test_the_parts_of_a_paragraph_are_joined_in_the_order_of_the_report():
    assert changes([f"{A} {B}"], [A, B.replace("flood", "theft")]) == (
        [("reworded", [0], [100, 101])], []
    )  # fmt: skip


@pytest.mark.parametrize("end, kept", [(".", True), ("?", True), ("!", True)])
def test_a_whole_sentence_of_eight_words_in_the_other_report_is_told_for_any_end_mark(end, kept):
    shared = f"{words('shared', 8)}{end}"
    other = f"{words('other', 10)}."
    old = read([(0, "paragraph", "S", shared), (1, "paragraph", "S", f"{FILLER}.")])
    new = read([(100, "paragraph", "S", shared), (101, "paragraph", "S", f"{FILLER}."),
                (102, "paragraph", "S", f"{shared} {other}")])  # fmt: skip
    found, _ = compare(old, new)
    assert [(c.change, c.partly) for c in found] == [("added", kept)]


@pytest.mark.parametrize(
    "old, new",
    [("Sales were 1,200.5 million in the United States last year and rose again",
      "Sales were 12 million in the United States last year and rose again"),
     *((f"Our lease of the main office expires in {month} and may be renewed again",
        "Our lease of the main office expires in June and may be renewed again")
       for month in ("January February March April May July August September October "
                     "November December").split())],
)  # fmt: skip
def test_numbers_in_any_format_and_every_month_name_alone_are_not_a_rewording(old, new):
    assert [c.change for c in run([old], [new])] == ["numbers_only"]


def test_a_paragraph_with_a_dash_of_any_kind_is_the_same_as_with_a_plain_one():
    assert changes(["Sales — up"], ["Sales - up"]) == ([], [[100]])


def test_the_edits_of_a_paragraph_show_its_words_as_the_filing_has_them():
    (change,) = run([QUOTES_OLD], [QUOTES_NEW])
    assert change.edits(cmp.Budget()) == [
        ("factories and one risk of fire in the Company’s south region",
         "factories and one risk of theft in the Company's south region")
    ]  # fmt: skip


def test_a_text_too_long_to_compare_is_refused_when_only_one_side_is_long():
    long = " ".join(f"w{i % 700}" for i in range(cmp.MAX_WORDS + 1))
    with pytest.raises(cmp.TooLong):
        run([long], [long[: -len(" w700")]])


def test_a_part_may_follow_a_word_with_a_cell_border_in_it():
    nine = words("x", 9) + "."
    assert changes([nine], [f"Cell a|b {nine} and more new words here."]) == (
        [("reworded", [0], [100])], []
    )  # fmt: skip


def test_the_first_place_where_a_part_stands_may_be_inside_a_word_and_the_next_one_not():
    eight = " ".join(["aa"] * 8)
    assert changes([eight], [f"ba {'a' * 16} more new words here"]) == (
        [("reworded", [0], [100])], []
    )  # fmt: skip

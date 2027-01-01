import hashlib
import os
import random
import time
from dataclasses import replace
from datetime import date
from decimal import Decimal
from itertools import count
from pathlib import Path

import psycopg
import pytest

from ledgerlens import processor
from ledgerlens.models import Block, Figure, ParsedDocument
from ledgerlens.processor import process_pending
from ledgerlens.reader import read_form4, read_html
from ledgerlens.validator import Invalid, _drop_conflicting, validate

FIXTURES = Path(__file__).parent / "fixtures"
MINI_10Q = (FIXTURES / "reader" / "mini_10q.xhtml").read_bytes()
TRADES = (FIXTURES / "form4" / "trades.xml").read_bytes()
OWNERS = (FIXTURES / "form4" / "owners.xml").read_bytes()
MALFORMED = (FIXTURES / "form4" / "malformed.xml").read_bytes()


@pytest.fixture
def raw_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("RAW_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def env(conn, raw_dir):
    """add(content, ...) stores a file and a downloaded document for it, committed because the
    processor commits. Everything is removed afterwards."""

    def new_entity(name="Acme"):
        entity = conn.execute(
            "INSERT INTO entities (kind, name, country) VALUES ('company', %s, 'US') RETURNING id",
            (name,),
        ).fetchone()[0]
        conn.commit()
        return entity

    entities = [new_entity()]
    numbers = count()

    def add(content, doc_type="10-Q", published="2025-01-01", entity=None, sha256=None):
        digest = hashlib.sha256(content).hexdigest()
        path = f"{digest[:2]}/{digest}"
        (raw_dir / digest[:2]).mkdir(exist_ok=True)
        (raw_dir / path).write_bytes(content)
        doc_id = conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at, sha256, storage_path, status) "
            "VALUES (%s, 'edgar', %s, 'f', %s, 'http://x', %s, %s, %s, 'downloaded') RETURNING id",
            (
                entity or entities[0],
                f"d{next(numbers)}",
                doc_type,
                published,
                sha256 or digest,
                path,
            ),
        ).fetchone()[0]
        conn.commit()
        return doc_id

    add.entity = new_entity
    add.default_entity = entities[0]
    yield add
    conn.rollback()
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM entities")
    conn.commit()


def one(conn, sql, *params):
    return conn.execute(sql, params).fetchone()[0]


def status(conn, doc_id):
    return conn.execute(
        "SELECT status, last_error FROM documents WHERE id = %s", (doc_id,)
    ).fetchone()


def tables(conn):
    return {
        t: one(conn, f"SELECT count(*) FROM {t}")
        for t in ("blocks", "figures", "insider_trades", "quarantine")
    }


def quarantined(conn, doc_id):
    return conn.execute(
        "SELECT stage, reason, block_id, payload FROM quarantine WHERE document_id = %s "
        "ORDER BY id",
        (doc_id,),
    ).fetchall()


def block(seq, parent_seq=None):
    return Block(seq=seq, kind="table", anchor=f"#b{seq}", text="t", parent_seq=parent_seq)


def figure(block_seq=0, value="100", decimals=None, concept="ex:X", method="xbrl", **kw):
    return Figure(
        block_seq=block_seq, concept=concept, value=Decimal(value), unit="USD",
        period_end=date(2025, 12, 31), decimals=decimals, method=method, **kw,
    )  # fmt: skip


def fake_reader(monkeypatch, parsed):
    monkeypatch.setattr(processor, "read_html", lambda content: parsed)


# --- the writer ---------------------------------------------------------------------------


def test_first_run_stores_everything_and_a_second_run_does_nothing(conn, env):
    doc = env(MINI_10Q)
    parsed = read_html(MINI_10Q)
    counts, failures = process_pending(conn)
    assert failures == {}
    assert counts == {
        "documents": 1,
        "blocks": len(parsed.blocks),
        "figures": len(parsed.figures),
        "trades": 0,
        "quarantined": len(parsed.issues),
    }
    assert status(conn, doc) == ("parsed", None)
    assert tables(conn)["blocks"] == len(parsed.blocks)
    assert tables(conn)["figures"] == len(parsed.figures)
    assert one(conn, "SELECT count(*) FROM blocks WHERE parent_seq IS NOT NULL") > 0
    before = tables(conn)
    assert process_pending(conn)[0]["documents"] == 0
    assert tables(conn) == before


def test_figures_point_at_a_block_of_their_own_document_with_its_entity(conn, env):
    first, second = env.default_entity, env.entity("Other")
    env(MINI_10Q, entity=first)
    env(MINI_10Q + b"<!-- other -->", entity=second, published="2025-02-01")
    env(TRADES, doc_type="4", entity=second, published="2025-03-01")
    process_pending(conn)
    for table in ("figures", "insider_trades"):
        assert one(conn, f"SELECT count(*) FROM {table}") > 0
        assert (
            one(
                conn,
                f"SELECT count(*) FROM {table} t LEFT JOIN blocks b ON b.id = t.block_id "
                "LEFT JOIN documents d ON d.id = b.document_id "
                "WHERE d.id IS NULL OR t.entity_id <> d.entity_id",
            )
            == 0
        )
    assert {e for (e,) in conn.execute("SELECT DISTINCT entity_id FROM figures")} == {first, second}


def test_form4_goes_to_read_form4_and_stores_every_trade_field(conn, env):
    doc = env(OWNERS, doc_type="4")
    amended = env(TRADES, doc_type="4/A", published="2025-02-01")
    counts, failures = process_pending(conn)
    expected = read_form4(OWNERS).trades + read_form4(TRADES).trades
    assert failures == {} and counts["trades"] == len(expected) and counts["figures"] == 0
    assert status(conn, amended)[0] == "parsed"
    rows = conn.execute(
        "SELECT plan_10b5_1, insider_cik, shares, price, issuer_name, is_derivative, "
        "exercise_price FROM insider_trades t JOIN blocks b ON b.id = t.block_id "
        "WHERE b.document_id = %s ORDER BY t.id",
        (doc,),
    ).fetchall()
    first = read_form4(OWNERS).trades
    assert rows == [
        (t.plan_10b5_1, t.insider_cik, t.shares, t.price, t.issuer_name, t.is_derivative,
         t.exercise_price)
        for t in first
    ]  # fmt: skip
    assert {r[0] for r in rows} == {False}
    assert {
        p for (p,) in conn.execute(
            "SELECT plan_10b5_1 FROM insider_trades t JOIN blocks b ON b.id = t.block_id "
            "WHERE b.document_id = %s", (amended,)
        )
    } == {True}  # fmt: skip
    # several owners share a block
    assert one(conn, "SELECT count(*) FROM insider_trades WHERE block_id = "
               "(SELECT min(block_id) FROM insider_trades)") > 1  # fmt: skip


# --- EX-13: its facts use the contexts and units of the 10-K of the same filing ------------


def split_filing():
    """MINI_10Q as a filing's two files: a main one with the contexts and units, and an exhibit
    with everything else."""
    start, end = MINI_10Q.index(b"<ix:resources>"), MINI_10Q.index(b"</ix:resources>")
    end += len(b"</ix:resources>")
    resources, head = MINI_10Q[start:end], MINI_10Q[: MINI_10Q.index(b"<body")]
    main = (
        head
        + b'<body><p>Annual report</p><div style="display:none"><ix:header>'
        + resources
        + b"</ix:header></div></body></html>"
    )
    return main, MINI_10Q[:start] + MINI_10Q[end:]


@pytest.mark.parametrize(
    "main_type, exhibit_type",
    [("10-K", "EX-13"), ("10-K", "EX-13.1"), ("10-K/A", "EX-13"), ("10-KT", "EX-13")],
)
def test_ex13_figures_use_the_contexts_of_its_10k(conn, env, main_type, exhibit_type):
    main, exhibit = split_filing()
    env(main, main_type)
    doc = env(exhibit, exhibit_type)
    assert process_pending(conn)[1] == {}
    stored = conn.execute(
        "SELECT concept, value, unit, period_start, period_end FROM figures f "
        "JOIN blocks b ON b.id = f.block_id WHERE b.document_id = %s ORDER BY f.id",
        (doc,),
    ).fetchall()
    whole = read_html(MINI_10Q).figures
    assert whole and stored == [
        (f.concept, f.value, f.unit, f.period_start, f.period_end) for f in whole
    ]


@pytest.mark.parametrize("problem", [
    "not downloaded", "other company", "other filing", "missing", "damaged"
])  # fmt: skip
def test_ex13_without_its_10k_is_reported_and_left_for_later(conn, env, raw_dir, problem):
    main, exhibit = split_filing()
    other = env.entity("Other") if problem == "other company" else None
    main_doc = env(main, "10-K", entity=other)
    path = raw_dir / one(conn, "SELECT storage_path FROM documents WHERE id = %s", main_doc)
    if problem == "other filing":
        conn.execute("UPDATE documents SET filing_ref = 'g' WHERE id = %s", (main_doc,))
        conn.commit()
    elif problem == "not downloaded":
        conn.execute(
            "UPDATE documents SET status = 'queued', storage_path = NULL WHERE id = %s", (main_doc,)
        )
        conn.commit()
    elif problem == "missing":
        path.unlink()
    elif problem == "damaged":
        path.write_bytes(b"<html><body><p>x</p></body></html>")
    doc = env(exhibit, "EX-13")
    _, failures = process_pending(conn)
    assert "original of the 10-K" in failures[doc]
    assert status(conn, doc) == ("downloaded", None)
    assert one(conn, "SELECT count(*) FROM blocks WHERE document_id = %s", doc) == 0


def test_oldest_published_first_and_limit(conn, env):
    late = env(MINI_10Q + b"<!-- 2 -->", published="2025-03-01")
    early = env(MINI_10Q, published="2025-01-01")
    counts, _ = process_pending(conn, limit=1)
    assert counts["documents"] == 1
    assert status(conn, early)[0] == "parsed" and status(conn, late)[0] == "downloaded"
    assert process_pending(conn)[0]["documents"] == 1


# --- failures ------------------------------------------------------------------------------


def test_unreadable_document_fails_with_a_reason_and_the_rest_go_on(conn, env):
    bad = env(MALFORMED, doc_type="4", published="2025-01-01")
    good = env(TRADES, doc_type="4", published="2025-02-01")
    counts, failures = process_pending(conn)
    assert counts["documents"] == 1 and counts["quarantined"] == 1
    assert list(failures) == [bad]
    state, error = status(conn, bad)
    assert state == "failed" and error == failures[bad]
    [(stage, reason, block_id, _)] = quarantined(conn, bad)
    assert (stage, reason, block_id) == ("reader", error, None)
    assert one(conn, "SELECT count(*) FROM blocks WHERE document_id = %s", bad) == 0
    assert status(conn, good)[0] == "parsed"


def test_changed_file_fails_the_document(conn, env):
    doc = env(MINI_10Q, sha256="0" * 64)
    _, failures = process_pending(conn)
    assert "sha256" in failures[doc]
    assert status(conn, doc)[0] == "failed" and tables(conn)["blocks"] == 0


def test_document_without_blocks_fails_in_the_validator(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    fake_reader(monkeypatch, ParsedDocument(blocks=[], figures=[], issues=[]))
    _, failures = process_pending(conn)
    assert failures == {doc: "document has no blocks"}
    assert quarantined(conn, doc)[0][:2] == ("validator", "document has no blocks")


def test_missing_raw_folder_is_raised_and_marks_nothing(conn, env, raw_dir, monkeypatch):
    doc = env(MINI_10Q)
    monkeypatch.setenv("RAW_DIR", str(raw_dir / "missing"))
    with pytest.raises(FileNotFoundError, match="RAW_DIR"):
        process_pending(conn)
    assert status(conn, doc) == ("downloaded", None)


def test_error_mid_document_leaves_nothing_half_written(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    real = processor._insert

    def broken(conn, table, records):
        if table == "figures":
            raise psycopg.errors.DiskFull("disk full")
        real(conn, table, records)

    monkeypatch.setattr(processor, "_insert", broken)
    with pytest.raises(psycopg.errors.DiskFull):
        process_pending(conn)
    conn.rollback()
    assert status(conn, doc) == ("downloaded", None)
    assert tables(conn) == {"blocks": 0, "figures": 0, "insider_trades": 0, "quarantine": 0}


# --- redo ----------------------------------------------------------------------------------


def test_redo_replaces_a_document_and_gives_the_same_counts(conn, env):
    env(MINI_10Q)
    env(OWNERS, doc_type="4", published="2025-02-01")
    first, _ = process_pending(conn)
    stored = tables(conn)
    old_ids = {i for (i,) in conn.execute("SELECT id FROM blocks")}
    assert process_pending(conn)[0]["documents"] == 0
    again, failures = process_pending(conn, redo=True)
    assert failures == {} and again == first
    assert tables(conn) == stored
    assert not old_ids & {i for (i,) in conn.execute("SELECT id FROM blocks")}


def test_redo_keeps_the_public_code_of_every_block(conn, env):
    env(MINI_10Q)
    process_pending(conn)
    codes = (
        "SELECT d.ref || '-' || b.ref, b.text "
        "FROM blocks b JOIN documents d ON d.id = b.document_id"
    )
    before, ids = set(conn.execute(codes)), set(conn.execute("SELECT id FROM blocks"))
    process_pending(conn, redo=True)
    assert before and set(conn.execute(codes)) == before
    assert not ids & set(conn.execute("SELECT id FROM blocks"))  # the row ids are new


def test_paragraphs_of_one_element_get_different_codes(conn, env):
    env(b"<html><body><p>First paragraph.<br><br>Second paragraph.</p></body></html>", "8-K")
    counts, failures = process_pending(conn)
    assert failures == {}
    rows = conn.execute("SELECT anchor, ref, text FROM blocks ORDER BY seq").fetchall()
    assert [text for *_, text in rows] == ["First paragraph.", "Second paragraph."]
    assert rows[0][0] == rows[1][0] and rows[0][1] != rows[1][1]


def test_redo_keeps_resolved_quarantine_and_replaces_open_rows(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    fake_reader(
        monkeypatch,
        ParsedDocument(blocks=[block(0)], figures=[figure(block_seq=7)], issues=["#x: odd"]),
    )
    process_pending(conn)
    assert len(quarantined(conn, doc)) == 2  # the issue and the figure without a block
    conn.execute(
        "UPDATE quarantine SET resolved_at = now() WHERE document_id = %s AND reason = '#x: odd'",
        (doc,),
    )
    conn.commit()
    process_pending(conn, redo=True)
    reasons = sorted(r for _, r, _, _ in quarantined(conn, doc))
    assert reasons.count("#x: odd") == 2  # the resolved one and the new one
    assert len(reasons) == 3  # plus the figure without a block, once


def test_redo_retries_reader_failures_but_not_download_failures(conn, env, monkeypatch):
    unreadable = env(MALFORMED, doc_type="4")
    never_downloaded = env(MINI_10Q)
    conn.execute(
        "UPDATE documents SET status = 'failed', storage_path = NULL, sha256 = NULL WHERE id = %s",
        (never_downloaded,),
    )
    conn.commit()
    process_pending(conn)
    assert status(conn, unreadable)[0] == "failed"
    monkeypatch.setattr(processor, "read_form4", lambda content: read_form4(TRADES))
    counts, failures = process_pending(conn, redo=True)
    assert failures == {} and counts["documents"] == 1
    assert status(conn, unreadable) == ("parsed", None)
    assert status(conn, never_downloaded)[0] == "failed"
    assert quarantined(conn, unreadable) == []


def test_failed_redo_keeps_a_parsed_document_and_does_not_pile_up_rows(conn, env, monkeypatch):
    doc = env(TRADES, doc_type="4")
    process_pending(conn)
    stored = tables(conn)
    ids = [i for (i,) in conn.execute("SELECT id FROM blocks ORDER BY id")]
    monkeypatch.setattr(processor, "read_form4", lambda content: 1 / 0)
    for _ in range(2):
        counts, failures = process_pending(conn, redo=True)
        assert counts["documents"] == 0 and "ZeroDivisionError" in failures[doc]
        assert failures[doc].startswith("redo failed, earlier data kept: ")
        assert status(conn, doc) == ("parsed", failures[doc])
        rows = quarantined(conn, doc)
        assert [(r[0], r[1]) for r in rows] == [("reader", failures[doc])]
        assert tables(conn) == stored | {"quarantine": 1}
        assert ids == [i for (i,) in conn.execute("SELECT id FROM blocks ORDER BY id")]
    monkeypatch.setattr(processor, "read_form4", read_form4)
    counts, failures = process_pending(conn, redo=True)
    assert failures == {} and counts["documents"] == 1
    assert status(conn, doc) == ("parsed", None) and quarantined(conn, doc) == []


def test_writing_a_document_clears_its_indexed_marker_but_a_failed_redo_does_not(
    conn, env, monkeypatch
):
    doc = env(TRADES, doc_type="4")

    def indexed():
        return one(conn, "SELECT indexed_at IS NOT NULL FROM documents WHERE id = %s", doc)

    process_pending(conn)
    assert not indexed()
    conn.execute("UPDATE documents SET indexed_at = now()")
    conn.commit()
    assert process_pending(conn)[0]["documents"] == 0 and indexed()
    monkeypatch.setattr(processor, "read_form4", lambda content: 1 / 0)
    process_pending(conn, redo=True)
    assert indexed()  # the earlier blocks, and so their passages, are still there
    monkeypatch.setattr(processor, "read_form4", read_form4)
    process_pending(conn, redo=True)
    assert not indexed()


def test_failed_redo_leaves_other_quarantine_rows_alone(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    fake_reader(monkeypatch, ParsedDocument(blocks=[block(0)], figures=[], issues=["#a: odd"]))
    process_pending(conn)
    before = quarantined(conn, doc)
    monkeypatch.setattr(processor, "read_html", read_html)
    conn.execute("UPDATE documents SET sha256 = %s WHERE id = %s", ("0" * 64, doc))
    conn.commit()
    _, failures = process_pending(conn, redo=True)
    assert "sha256" in failures[doc] and status(conn, doc)[0] == "parsed"
    after = quarantined(conn, doc)
    assert after[:2] == before and len(after) == 3
    assert after[2][:2] == ("reader", failures[doc])


def test_failed_redo_of_an_unparsed_document_still_fails_it(conn, env, monkeypatch):
    doc = env(TRADES, doc_type="4")
    monkeypatch.setattr(processor, "read_form4", lambda content: 1 / 0)
    _, failures = process_pending(conn, redo=True)
    assert not failures[doc].startswith("redo failed") and status(conn, doc)[0] == "failed"


# --- validation ----------------------------------------------------------------------------


def test_reader_issues_and_missing_figures_are_quarantined(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    fake_reader(monkeypatch, ParsedDocument(blocks=[block(0)], figures=[], issues=["#a: odd"]))
    counts, failures = process_pending(conn)
    assert failures == {} and counts["quarantined"] == 2
    assert [q[:2] for q in quarantined(conn, doc)] == [
        ("reader", "#a: odd"),
        ("validator", "10-Q without any figure"),
    ]
    assert status(conn, doc)[0] == "parsed"


@pytest.mark.parametrize("doc_type, warns", [("10-K", True), ("10-K/A", True), ("8-K", False)])
def test_only_annual_and_quarterly_reports_need_figures(doc_type, warns):
    parsed = ParsedDocument(blocks=[block(0)], figures=[], issues=[])
    assert bool(validate(doc_type, parsed)[2]) is warns


def test_figure_without_a_block_is_rejected_and_the_rest_kept(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    lost = figure(block_seq=5, value="1.5")
    fake_reader(
        monkeypatch,
        ParsedDocument(blocks=[block(0), block(1)], figures=[figure(1), lost], issues=[]),
    )
    counts, _ = process_pending(conn)
    assert (counts["blocks"], counts["figures"], counts["quarantined"]) == (2, 1, 1)
    [(stage, reason, block_id, payload)] = quarantined(conn, doc)
    assert (stage, block_id) == ("validator", None) and "missing block 5" in reason
    assert payload["value"] == "1.5" and payload["concept"] == "ex:X"


def test_trade_without_a_block_is_rejected(conn, env, monkeypatch):
    doc = env(TRADES, doc_type="4")
    parsed = read_form4(TRADES)
    lost = parsed.trades[0].__class__(**{**vars(parsed.trades[0]), "block_seq": 99})
    monkeypatch.setattr(
        processor, "read_form4", lambda content: ParsedDocument(
            blocks=parsed.blocks, figures=[], issues=[], trades=[lost, *parsed.trades[1:]]
        )
    )  # fmt: skip
    counts, _ = process_pending(conn)
    assert counts["trades"] == len(parsed.trades) - 1
    [(stage, reason, _, payload)] = quarantined(conn, doc)
    assert stage == "validator" and "missing block 99" in reason
    assert payload["insider_cik"] == parsed.trades[0].insider_cik


def test_conflicting_tagged_figures_are_all_quarantined_with_their_block(conn, env, monkeypatch):
    doc = env(MINI_10Q)
    fake_reader(
        monkeypatch,
        ParsedDocument(
            blocks=[block(0), block(1), block(2), block(3)],
            figures=[
                figure(0, "100", 0),
                figure(1, "105", 0),
                figure(2, "7", 0, concept="ex:Other"),
                figure(3, "9", 0, concept="ex:Other"),
            ],
            issues=[],
        ),
    )
    process_pending(conn)
    assert one(conn, "SELECT count(*) FROM figures") == 0
    assert tables(conn)["blocks"] == 4
    rows = quarantined(conn, doc)
    assert len(rows) == 4 and all(r[0] == "validator" and r[2] is not None for r in rows)
    assert {r[3]["value"] for r in rows} == {"100", "105", "7", "9"}


def interval_cases():
    f = figure
    return [
        ("rounded and precise agree", [f(0, "784000000", -6), f(1, "800000000", -8)], 2),
        ("exact values differ", [f(0, "100"), f(1, "101")], 0),
        ("equal exact values", [f(0, "100"), f(1, "100")], 2),
        ("touching intervals agree", [f(0, "100", 0), f(1, "101", 0)], 2),
        ("one disagrees with both", [f(0, "100", 0), f(1, "100", 0), f(2, "105", 0)], 0),
        ("rounding hides nothing", [f(0, "1000", -3), f(1, "1400", -3)], 2),
        ("different dimensions", [f(0, "1"), f(1, "2", dimensions={"a": "b"})], 2),
        ("different period", [f(0, "1"), f(1, "2", period_start=date(2025, 1, 1))], 2),
        ("different concept", [f(0, "1"), f(1, "2", concept="ex:Y")], 2),
        ("untagged are not compared", [f(0, "1", method="rule"), f(1, "2", method="rule")], 2),
    ]


@pytest.mark.parametrize("figures, kept", [c[1:] for c in interval_cases()],
                         ids=[c[0] for c in interval_cases()])  # fmt: skip
def test_consistency_within_rounding(figures, kept):
    parsed = ParsedDocument(blocks=[block(0), block(1), block(2)], figures=figures, issues=[])
    assert len(validate("8-K", parsed)[0]) == kept


def test_invalid_block_structure_is_refused():
    for blocks in ([block(0), block(0)], [block(0, parent_seq=1), block(1)]):
        with pytest.raises(Invalid):
            validate("8-K", ParsedDocument(blocks=blocks, figures=[], issues=[]))


# --- one bad document must not stop the run -------------------------------------------------

GOOD = ParsedDocument(blocks=[block(0)], figures=[figure(0)], issues=[])
TRADE_DOC = read_form4(TRADES)
BAD_DIMENSIONS = {None: "ex:A", "ex:Axis": "ex:M"}  # explicitMember without a dimension


def bad_documents():
    """What a reader could hand over for one odd document: (id, parsed, expected error name)."""
    one_block = [block(0)]
    trade = TRADE_DOC.trades[0]

    def doc(**kw):
        return (
            ParsedDocument(blocks=one_block, figures=[], issues=[])
            if not kw
            else ParsedDocument(**({"blocks": one_block, "figures": [], "issues": []} | kw))
        )

    return [
        ("huge-value", doc(figures=[figure(0, "1E+999999", 0)]), "NumericValueOutOfRange"),
        ("huge-decimals", doc(figures=[figure(0, decimals=99999999999)]), "NumericValueOutOfRange"),
        (
            "tiny-decimals",  # compared with each other in the validator
            doc(
                blocks=[block(0), block(1)],
                figures=[figure(0, decimals=-99999999999), figure(1, decimals=-99999999999)],
            ),
            "Overflow",
        ),
        (
            "tiny-decimals-alone",  # reaches the database
            doc(figures=[figure(0, decimals=-99999999999)]),
            "NumericValueOutOfRange",
        ),
        (
            "dimension-without-name",
            doc(figures=[figure(0, dimensions=BAD_DIMENSIONS)]),
            "TypeError",
        ),
        (
            "long-concept",
            doc(figures=[figure(0, concept=os.urandom(4500).hex()[:6000])]),
            "ProgramLimitExceeded",
        ),
        ("nul-in-text", doc(blocks=[replace(block(0), text="a\x00b")]), "DataError"),
        (
            "negative-shares",
            doc(figures=[], trades=[replace(trade, shares=Decimal("-5"))]),
            "CheckViolation",
        ),
        ("owner-twice", doc(figures=[], trades=[trade, trade]), "UniqueViolation"),
    ]


def by_content(monkeypatch, parsed_by_content):
    monkeypatch.setattr(processor, "read_html", lambda content: parsed_by_content[content])
    monkeypatch.setattr(processor, "read_form4", lambda content: parsed_by_content[content])


BAD = MINI_10Q + b"<!-- bad -->"
GOOD_CONTENT = MINI_10Q + b"<!-- good -->"


@pytest.mark.parametrize("parsed, error", [d[1:] for d in bad_documents()],
                         ids=[d[0] for d in bad_documents()])  # fmt: skip
def test_a_document_that_breaks_reading_or_storing_fails_alone(
    conn, env, monkeypatch, parsed, error
):
    bad = env(BAD, doc_type="4", published="2025-01-01")  # a Form 4 so its trades are read too
    good = env(GOOD_CONTENT, published="2025-02-01")
    by_content(monkeypatch, {BAD: parsed, GOOD_CONTENT: GOOD})
    counts, failures = process_pending(conn)
    assert list(failures) == [bad] and error in failures[bad]
    assert len(failures[bad]) <= processor.MESSAGE_CHARS and "\x00" not in failures[bad]
    assert "Failing row" not in failures[bad]
    assert status(conn, bad) == ("failed", failures[bad])
    [(stage, reason, _, _)] = quarantined(conn, bad)
    assert reason == failures[bad] and stage in ("validator", "writer")
    assert one(conn, "SELECT count(*) FROM blocks WHERE document_id = %s", bad) == 0
    assert status(conn, good) == ("parsed", None) and counts["documents"] == 1
    assert tables(conn)["figures"] == 1 and tables(conn)["insider_trades"] == 0
    # the next run does not meet it again
    assert process_pending(conn) == (dict.fromkeys(counts, 0), {})


def test_a_reader_crash_with_long_text_is_cut_short(conn, env, monkeypatch):
    doc = env(MINI_10Q)

    def reader(content):
        raise ValueError("x" * 5000 + "\x00 secret text")

    monkeypatch.setattr(processor, "read_html", reader)
    _, failures = process_pending(conn)
    assert len(failures[doc]) <= processor.MESSAGE_CHARS and "\x00" not in failures[doc]
    assert quarantined(conn, doc)[0][:2] == ("reader", failures[doc])


def test_a_storing_error_on_a_parsed_document_keeps_its_data_on_redo(conn, env, monkeypatch):
    doc = env(BAD)
    by_content(monkeypatch, {BAD: GOOD})
    process_pending(conn)
    stored = tables(conn)
    ids = [i for (i,) in conn.execute("SELECT id FROM blocks ORDER BY id")]
    by_content(monkeypatch, {BAD: ParsedDocument([block(0)], [figure(0, "1E+999999", 0)], [])})
    _, failures = process_pending(conn, redo=True)
    assert failures[doc].startswith("redo failed, earlier data kept: ")
    assert "NumericValueOutOfRange" in failures[doc]
    assert status(conn, doc) == ("parsed", failures[doc])
    assert tables(conn) == stored | {"quarantine": 1}
    assert ids == [i for (i,) in conn.execute("SELECT id FROM blocks ORDER BY id")]


class Boom:
    """Raises `error` on the first call, like a failing reader or insert."""

    def __init__(self, error):
        self.error = error

    def __call__(self, *args):
        raise self.error


ENVIRONMENT = [
    psycopg.errors.DiskFull("disk full"),
    psycopg.errors.OutOfMemory("out of memory"),
    psycopg.errors.AdminShutdown("terminating connection"),
    psycopg.errors.ConnectionFailure("connection lost"),
    psycopg.errors.SyntaxError("our own bug"),
    psycopg.OperationalError("no connection"),
    OSError(28, "No space left on device"),
    MemoryError(),
]


@pytest.mark.parametrize("error", ENVIRONMENT, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("where", ["read", "write"])
def test_environment_errors_stop_the_run_and_mark_nothing(conn, env, monkeypatch, error, where):
    doc = env(MINI_10Q)
    if where == "read":
        monkeypatch.setattr(processor, "read_html", Boom(error))
    else:
        monkeypatch.setattr(processor, "_insert", Boom(error))
    with pytest.raises(type(error)):
        process_pending(conn)
    conn.rollback()
    assert status(conn, doc) == ("downloaded", None)
    assert tables(conn) == {"blocks": 0, "figures": 0, "insider_trades": 0, "quarantine": 0}


def test_an_unreadable_file_is_an_environment_problem(conn, env, raw_dir):
    doc = env(MINI_10Q)
    digest = hashlib.sha256(MINI_10Q).hexdigest()
    (raw_dir / digest[:2] / digest).chmod(0)
    try:
        with pytest.raises(PermissionError):
            process_pending(conn)
    finally:
        (raw_dir / digest[:2] / digest).chmod(0o644)
    conn.rollback()
    assert status(conn, doc) == ("downloaded", None)


def lose(raw_dir, content):
    digest = hashlib.sha256(content).hexdigest()
    (raw_dir / digest[:2] / digest).unlink()


def test_a_missing_original_is_reported_and_left_alone_while_the_rest_go_on(conn, env, raw_dir):
    lost = env(MINI_10Q, published="2025-01-01")
    fine = env(MINI_10Q + b"<!-- 2 -->", published="2025-02-01")
    lose(raw_dir, MINI_10Q)
    counts, failures = process_pending(conn)
    assert list(failures) == [lost] and "download --repair" in failures[lost]
    assert counts["documents"] == 1
    assert status(conn, lost) == ("downloaded", None) and quarantined(conn, lost) == []
    assert status(conn, fine)[0] == "parsed"


def test_a_missing_original_of_a_parsed_document_changes_nothing_on_redo(conn, env, raw_dir):
    doc = env(MINI_10Q)
    process_pending(conn)
    stored = tables(conn)
    lose(raw_dir, MINI_10Q)
    _, failures = process_pending(conn, redo=True)
    assert "download --repair" in failures[doc]
    assert status(conn, doc) == ("parsed", None) and tables(conn) == stored


def test_missing_originals_from_the_start_mean_the_wrong_folder(conn, env, raw_dir):
    docs = []
    for n in range(processor.MISSING_STOP):
        content = MINI_10Q + b"<!-- %d -->" % n
        docs.append(env(content, published=f"2025-01-0{n + 1}"))
        lose(raw_dir, content)
    with pytest.raises(FileNotFoundError, match="RAW_DIR.*download --repair"):
        process_pending(conn)
    conn.rollback()
    assert {status(conn, d) for d in docs} == {("downloaded", None)}


def test_missing_originals_after_a_found_one_are_only_reported(conn, env, raw_dir):
    env(MINI_10Q, published="2025-01-01")
    lost = []
    for n in range(processor.MISSING_STOP):
        content = MINI_10Q + b"<!-- %d -->" % n
        lost.append(env(content, published=f"2025-02-0{n + 1}"))
        lose(raw_dir, content)
    counts, failures = process_pending(conn)
    assert counts["documents"] == 1 and sorted(failures) == lost


# --- the consistency check stays fast and gives the same answer -------------------------------


def brute_force(figures):
    """The pairwise rule, written the slow way."""
    from ledgerlens.validator import _interval

    tagged = [f for f in figures if f.method == "xbrl"]
    dropped = set()
    for i, f in enumerate(tagged):
        for g in tagged:
            same = (f.concept, f.unit, f.period_start, f.period_end, f.dimensions) == (
                g.concept, g.unit, g.period_start, g.period_end, g.dimensions
            )  # fmt: skip
            if same and (_interval(f)[1] < _interval(g)[0] or _interval(g)[1] < _interval(f)[0]):
                dropped.add(i)
    tagged_kept = [f for i, f in enumerate(tagged) if i not in dropped]
    return [f for f in figures if f.method != "xbrl" or f in tagged_kept]


def test_consistency_check_matches_the_pairwise_rule():
    rng = random.Random(7)
    for _ in range(300):
        figures = [
            figure(
                n,
                str(rng.randint(90, 110)),
                rng.choice([None, 0, 1, -1, 2]),
                concept=rng.choice(["ex:A", "ex:B"]),
                method=rng.choice(["xbrl", "xbrl", "rule"]),
                dimensions=rng.choice([{}, {"d": "m"}]),
            )
            for n in range(rng.randint(1, 8))
        ]
        # equal figures at one position compare equal, so compare by identity of position
        expected = brute_force(figures)
        kept, flags = _drop_conflicting(figures)
        assert [id(f) for f in kept] == [id(f) for f in expected]
        assert len(flags) == len(figures) - len(kept)


def test_consistency_check_is_fast_on_thousands_of_identical_facts():
    figures = [figure(0, "100", -3) for _ in range(8000)]
    started = time.perf_counter()
    kept, flags = _drop_conflicting(figures)
    assert (len(kept), flags) == (8000, [])
    assert time.perf_counter() - started < 1
    figures += [figure(0, "9000", -3)]
    kept, flags = _drop_conflicting(figures)
    assert kept == [] and len(flags) == 8001


# --- current_figures -----------------------------------------------------------------------


@pytest.fixture
def facts(conn):
    entity = conn.execute(
        "INSERT INTO entities (kind, name, country) VALUES ('company', 'Acme', 'US') RETURNING id"
    ).fetchone()[0]
    docs = {}

    def add(doc, value, decimals=None, published=None, concept="ex:X", dimensions="{}"):
        if doc not in docs:
            docs[doc] = conn.execute(
                "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, "
                "url, published_at) VALUES (%s, 'edgar', %s, 'f', '10-K', 'http://x', %s) "
                "RETURNING id",
                (entity, doc, published),
            ).fetchone()[0]
        seq = one(conn, "SELECT count(*) FROM blocks WHERE document_id = %s", docs[doc])
        block_id = conn.execute(
            "INSERT INTO blocks (document_id, seq, kind, anchor, text) "
            "VALUES (%s, %s, 'fact', %s, 't') RETURNING id",
            (docs[doc], seq, f"#f{seq}"),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO figures (entity_id, block_id, concept, value, unit, period_start, "
            "period_end, dimensions, decimals, method) VALUES (%s, %s, %s, %s, 'USD', "
            "'2025-01-01', '2025-12-31', %s, %s, 'xbrl')",
            (entity, block_id, concept, value, dimensions, decimals),
        )

    def current(concept="ex:X", dimensions="{}"):
        rows = conn.execute(
            "SELECT value FROM current_figures WHERE concept = %s AND dimensions = %s",
            (concept, dimensions),
        ).fetchall()
        return [v for (v,) in rows]

    add.current = current
    return add


def test_view_newer_equally_precise_value_wins(facts):
    facts("a", 100, 0, "2025-01-01")
    facts("b", 101, 0, "2026-01-01")
    assert facts.current() == [101]


def test_view_rounded_restatement_does_not_hide_the_precise_value_it_agrees_with(facts):
    facts("old", 784_000_000, -6, "2025-01-01")
    facts("new", 800_000_000, -8, "2026-01-01")
    assert facts.current() == [784_000_000]


def test_view_real_restatement_wins_even_if_less_precise(facts):
    facts("old", 784_000_000, -6, "2025-01-01")
    facts("new", 900_000_000, -8, "2026-01-01")
    assert facts.current() == [900_000_000]


def test_view_chain_old_precise_restated_precise_newest_rounded(facts):
    facts("old", 784_000_000, -6, "2025-01-01")
    facts("restated", 790_000_000, -6, "2026-01-01")
    facts("newest", 800_000_000, -8, "2027-01-01")
    assert facts.current() == [790_000_000]


def test_view_rounded_then_newer_precise_value_wins(facts):
    facts("old", 800_000_000, -8, "2025-01-01")
    facts("new", 784_000_000, -6, "2026-01-01")
    assert facts.current() == [784_000_000]


def test_view_most_precise_wins_inside_one_document_and_exact_beats_rounded(facts):
    facts("a", 800_000_000, -8, "2025-01-01")
    facts("a", 784_000_000, -6)
    facts("a", 784_123_456, None)
    assert facts.current() == [784_123_456]


def test_view_less_precise_restatement_that_disagrees_wins_over_a_chain(facts):
    facts("a", 784_000_000, -6, "2025-01-01")
    facts("b", 800_000_000, -8, "2026-01-01")
    facts("c", 1_000_000_000, -8, "2027-01-01")
    assert facts.current() == [1_000_000_000]


def test_view_keeps_one_row_per_concept_and_dimensions(facts):
    facts("a", 1, 0, "2025-01-01")
    facts("a", 2, 0, concept="ex:Y")
    facts("a", 3, 0, dimensions='{"ex:Axis": "ex:M"}')
    facts("b", 4, 0, "2026-01-01")
    assert facts.current() == [4]
    assert facts.current("ex:Y") == [2]
    assert facts.current(dimensions='{"ex:Axis": "ex:M"}') == [3]

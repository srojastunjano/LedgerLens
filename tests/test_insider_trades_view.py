"""current_insider_trades: a trade is left out only when a later 4/A of the same filing, by the
same insider for the same issuer, restates that same row exactly once on both sides."""

from datetime import date, datetime, timezone
from itertools import count

import pytest

INSIDER, ISSUER = "0001000001", "0002000002"
COLUMNS = (
    "entity_id block_id issuer_cik issuer_name insider_name insider_cik relationship security "
    "is_derivative is_holding trade_date code acquired_disposed shares price shares_after "
    "ownership ownership_nature exercise_price expiration_date underlying_security "
    "underlying_shares plan_10b5_1 original_submitted"
).split()


@pytest.fixture
def filing(conn):
    """filing("4", "2025-03-03", [row, ...]) stores a document with one block and trade per row
    and returns its id. A row is a dict of changes to a plain common-stock sale."""
    entity = conn.execute(
        "INSERT INTO entities (kind, name, country) VALUES ('company', 'Acme', 'US') RETURNING id"
    ).fetchone()[0]
    ids = count(1)

    def add(doc_type, published, rows, original=None):
        n = next(ids)
        published = datetime.fromisoformat(published).replace(tzinfo=timezone.utc)
        doc = conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
            "published_at) VALUES (%s, 'edgar', %s, %s, %s, 'http://x', %s) RETURNING id",
            (entity, f"d{n}", f"d{n}", doc_type, published),
        ).fetchone()[0]
        for seq, change in enumerate(rows):
            block = conn.execute(
                "INSERT INTO blocks (document_id, seq, kind, anchor, text) "
                "VALUES (%s, %s, 'table', %s, 't') RETURNING id",
                (doc, seq, f"/*[{seq + 1}]"),
            ).fetchone()[0]
            row = {
                "entity_id": entity,
                "block_id": block,
                "issuer_cik": ISSUER,
                "issuer_name": "Acme Widgets",
                "insider_name": "Rivera Jordan",
                "insider_cik": INSIDER,
                "security": "Common Stock",
                "is_derivative": False,
                "is_holding": False,
                "trade_date": date(2025, 3, 1),
                "code": "S",
                "acquired_disposed": "D",
                "shares": 100,
                "price": 10,
                "shares_after": 900,
                "ownership": "D",
                "original_submitted": original,
            } | change
            conn.execute(
                f"INSERT INTO insider_trades ({', '.join(row)}) "
                f"VALUES ({', '.join(['%s'] * len(row))})",
                list(row.values()),
            )
        return doc

    return add


def shown(conn):
    """(document id, shares_after, amended_by) of every row in the view, in document order."""
    return conn.execute(
        "SELECT document_id, shares_after, amended_by FROM current_insider_trades "
        "ORDER BY document_id, shares_after"
    ).fetchall()


def test_columns_are_those_of_the_table_plus_where_it_came_from(conn, filing):
    filing("4/A", "2025-03-05T12:00", [{}], original=date(2025, 3, 3))
    cur = conn.execute("SELECT * FROM current_insider_trades")
    names = [c.name for c in cur.description]
    assert set(COLUMNS) <= set(names)
    assert set(names) - set(COLUMNS) == {
        "id", "document_id", "doc_type", "published_at", "amended_by",
    }  # fmt: skip
    row = dict(zip(names, cur.fetchone(), strict=True))
    assert row["doc_type"] == "4/A" and row["original_submitted"] == date(2025, 3, 3)


def test_amendment_restating_every_row_replaces_the_original(conn, filing):
    # Like a real pair: same rows, corrected amounts.
    old = filing("4", "2025-03-03T12:00", [{"shares": 22, "shares_after": 1}, {"code": "F"}])
    new = filing(
        "4/A", "2025-03-09T12:00", [{"shares": 25, "shares_after": 2}, {"code": "F"}],
        original=date(2025, 3, 3),
    )  # fmt: skip
    rows = conn.execute(
        "SELECT document_id, shares, amended_by FROM current_insider_trades "
        "ORDER BY document_id, shares"
    ).fetchall()
    assert {r[0] for r in rows} == {new} and old not in {r[0] for r in rows}
    assert [r[1] for r in rows] == [25, 100]
    assert {r[2] for r in rows} == {None}  # nothing later amends the amendment


def test_amendment_restating_some_rows_keeps_the_rest_and_adds_new_ones(conn, filing):
    old = filing(
        "4", "2025-03-03T12:00",
        [{"trade_date": date(2025, 3, 2), "shares_after": 1},
         {"trade_date": date(2025, 3, 3), "shares_after": 2}],
    )  # fmt: skip
    new = filing(
        "4/A", "2025-03-09T12:00",
        [{"trade_date": date(2025, 3, 3), "shares_after": 20},   # restates the second row
         {"trade_date": date(2025, 3, 1), "shares_after": 30}],  # no counterpart: a new row
        original=date(2025, 3, 3),
    )  # fmt: skip
    assert shown(conn) == [(old, 1, new), (new, 20, None), (new, 30, None)]


def test_a_change_to_the_nature_of_ownership_keeps_both_rows(conn, filing):
    old = filing("4", "2025-03-03T12:00", [{"ownership": "I", "ownership_nature": "See Footnotes"}])
    new = filing(
        "4/A", "2025-03-09T12:00", [{"ownership": "I", "ownership_nature": "By Family Trust"}],
        original=date(2025, 3, 3),
    )  # fmt: skip
    assert [(d, a) for d, _, a in shown(conn)] == [(old, new), (new, None)]


@pytest.mark.parametrize(
    "change",
    [
        {"security": "Class B Common Stock"},
        {"is_derivative": True},
        {"is_holding": True, "trade_date": None, "code": None, "acquired_disposed": None,
         "shares": None, "price": None},
        {"trade_date": date(2025, 3, 2)},
        {"code": "M"},
        {"acquired_disposed": "A"},
        {"ownership": "I"},
        {"ownership_nature": "By Trust"},
        {"is_derivative": True, "exercise_price": 5},
        {"is_derivative": True, "expiration_date": date(2030, 1, 1)},
        {"is_derivative": True, "underlying_security": "Class A"},
        {"issuer_cik": "0009999999"},
        {"insider_cik": "0009999998"},
    ],
    ids=lambda c: "+".join(c),
)  # fmt: skip
def test_rows_that_differ_in_the_key_are_not_the_same_row(conn, filing, change):
    derivative = {"exercise_price", "expiration_date", "underlying_security"} & set(change)
    base = {"is_derivative": True} if derivative else {}
    old = filing("4", "2025-03-03T12:00", [base])
    new = filing("4/A", "2025-03-09T12:00", [base | change], original=date(2025, 3, 3))
    assert {d for d, _, _ in shown(conn)} == {old, new}


def test_corrected_amounts_do_not_change_the_row(conn, filing):
    filing("4", "2025-03-03T12:00", [{"shares": 1, "price": 1, "shares_after": 1}])
    new = filing(
        "4/A", "2025-03-09T12:00", [{"shares": 2, "price": None, "shares_after": 2}],
        original=date(2025, 3, 3),
    )  # fmt: skip
    assert [d for d, _, _ in shown(conn)] == [new]


def test_several_rows_alike_on_one_day_are_never_matched(conn, filing):
    # Three fills on one day at different prices: which one was restated is unknown.
    old = filing("4", "2025-03-03T12:00", [{"price": 10}, {"price": 11}, {"price": 12}])
    new = filing(
        "4/A", "2025-03-09T12:00", [{"price": 10}, {"price": 11}], original=date(2025, 3, 3)
    )
    docs = [d for d, _, _ in shown(conn)]
    assert docs.count(old) == 3 and docs.count(new) == 2
    # One row against two alike in the amendment is no match either.
    old2 = filing("4", "2025-04-03T12:00", [{"trade_date": date(2025, 4, 1)}])
    new2 = filing(
        "4/A", "2025-04-09T12:00", [{"trade_date": date(2025, 4, 1), "price": p} for p in (1, 2)],
        original=date(2025, 4, 3),
    )  # fmt: skip
    assert {d for d, _, _ in shown(conn)} >= {old2, new2}
    assert [d for d, _, _ in shown(conn)].count(new2) == 2


def test_latest_amendment_wins_and_earlier_ones_keep_what_it_does_not_restate(conn, filing):
    day = lambda d: {"trade_date": date(2025, 3, d)}  # noqa: E731
    first = filing(
        "4", "2025-03-03T12:00", [day(1) | {"shares_after": 1}, day(2) | {"shares_after": 2}]
    )
    a1 = filing(
        "4/A", "2025-03-09T12:00", [day(1) | {"shares_after": 10}, day(2) | {"shares_after": 20}],
        original=date(2025, 3, 3),
    )  # fmt: skip
    a2 = filing(
        "4/A", "2025-03-15T12:00", [day(1) | {"shares_after": 100}], original=date(2025, 3, 3)
    )
    assert shown(conn) == [(a1, 20, a2), (a2, 100, None)]
    assert first not in {d for d, _, _ in shown(conn)}


def test_amendments_of_other_filings_do_not_match(conn, filing):
    old = filing("4", "2025-03-03T12:00", [{}])
    other = filing("4/A", "2025-03-09T12:00", [{}], original=date(2025, 3, 4))  # another date
    unknown = filing("4/A", "2025-03-10T12:00", [{}])  # does not say which filing it amends
    assert {d for d, _, _ in shown(conn)} == {old, other, unknown}


def test_the_original_is_dated_by_new_york_time(conn, filing):
    # Accepted 21:30 in New York on 3 March, which is 4 March in UTC: still filed on the 3rd.
    old = filing("4", "2025-03-04T02:30", [{}])
    new = filing("4/A", "2025-03-09T12:00", [{}], original=date(2025, 3, 3))
    assert [d for d, _, _ in shown(conn)] == [new]
    assert old not in {d for d, _, _ in shown(conn)}


def test_a_plain_form_4_never_hides_anything(conn, filing):
    a = filing("4", "2025-03-03T12:00", [{}])
    b = filing("4", "2025-03-04T12:00", [{}])
    assert {d for d, _, _ in shown(conn)} == {a, b}


def test_each_owner_of_a_joint_filing_is_matched_on_its_own(conn, filing):
    other = {"insider_cik": "0001000009", "insider_name": "Second Owner"}
    filing("4", "2025-03-03T12:00", [{}, other])
    new = filing("4/A", "2025-03-09T12:00", [{}], original=date(2025, 3, 3))  # first owner only
    rows = conn.execute(
        "SELECT document_id, insider_cik, amended_by FROM current_insider_trades "
        "ORDER BY insider_cik, document_id"
    ).fetchall()
    assert [(r[1], r[0] == new) for r in rows] == [(INSIDER, True), ("0001000009", False)]
    assert rows[1][2] is None  # the amendment is not by this owner: nothing says it was corrected

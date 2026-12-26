from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ledgerlens.reader import read_form4, resolve_anchor

FIXTURES = Path(__file__).parent / "fixtures" / "form4"


def load(name):
    content = (FIXTURES / name).read_bytes()
    return content, read_form4(content)


def table_rows(block):
    return dict(map(tuple, block.table_data["rows"]))


def test_purchase_sale_grant_and_holding():
    content, doc = load("trades.xml")
    assert doc.issues == []
    buy, sale, grant, holding = doc.trades
    assert (buy.code, buy.acquired_disposed, buy.shares, buy.price) == (
        "P", "A", Decimal("1000"), Decimal("21.50"),
    )  # fmt: skip
    assert buy.trade_date == date(2025, 3, 10)
    assert buy.shares_after == Decimal("11000")
    assert (buy.issuer_cik, buy.issuer_name) == ("0001234567", "ACME WIDGETS INC")
    assert (buy.insider_cik, buy.insider_name) == ("0009990001", "Rivera Jordan Q.")
    assert buy.relationship == "Director; Officer (Chief Financial Officer)"
    assert (buy.ownership, buy.ownership_nature) == ("D", None)
    assert not buy.is_derivative and not buy.is_holding

    assert (sale.code, sale.acquired_disposed, sale.price) == ("S", "D", Decimal("30.1234"))
    assert (sale.ownership, sale.ownership_nature) == ("I", "By Family Trust")

    # A grant with no price: None, not 0.
    assert (grant.code, grant.shares, grant.price) == ("A", Decimal("5000"), None)

    assert holding.is_holding and not holding.is_derivative
    assert holding.security == "Class B Common Stock"
    assert holding.shares_after == Decimal("300")
    assert (holding.trade_date, holding.code, holding.acquired_disposed) == (None, None, None)
    assert (holding.shares, holding.price) == (None, None)

    # One table block per row, in the order of the filing; each record points at its own.
    assert [b.kind for b in doc.blocks] == ["table"] * 4 + ["paragraph"]
    assert [t.block_seq for t in doc.trades] == [0, 1, 2, 3]
    assert [b.seq for b in doc.blocks] == [0, 1, 2, 3, 4]
    assert doc.blocks[0].section == "Table I: non-derivative securities"
    assert table_rows(doc.blocks[0])["Price per share"] == "21.50"
    assert "Price per share" not in table_rows(doc.blocks[2])
    assert "Price per share | 21.50" in doc.blocks[0].text


def test_footnotes_are_blocks_and_part_of_the_row():
    _, doc = load("trades.xml")
    note = doc.blocks[-1]
    assert (note.kind, note.section, note.text) == (
        "paragraph", "Footnotes", "F1: Sold under a Rule 10b5-1 trading plan.",
    )  # fmt: skip
    rows = table_rows(doc.blocks[1])
    assert rows["Shares"] == "250 [F1]"
    assert rows["Footnote F1"] == "Sold under a Rule 10b5-1 trading plan."
    assert "Footnote F1" not in table_rows(doc.blocks[0])


def test_derivative_transaction_and_holding():
    _, doc = load("derivative.xml")
    assert doc.issues == []
    option, units = doc.trades
    assert option.is_derivative and not option.is_holding
    assert option.relationship == "Officer (VP, Operations)"
    assert (option.code, option.acquired_disposed, option.shares) == ("M", "D", Decimal("2000"))
    assert option.price == Decimal("0")  # filed as 0, not blank
    assert option.exercise_price == Decimal("18.75")
    assert option.expiration_date == date(2031, 3, 11)
    assert option.underlying_security == "Common Stock"
    assert option.underlying_shares == Decimal("2000")
    assert option.shares_after == Decimal("6000")

    assert units.is_derivative and units.is_holding
    assert units.exercise_price is None and units.expiration_date is None  # footnote only
    assert units.underlying_shares == Decimal("800")
    rows = table_rows(doc.blocks[1])
    assert rows["Conversion or exercise price"] == "[F1]"
    assert rows["Footnote F1"].startswith("Each unit converts")
    assert doc.blocks[1].section == "Table II: derivative securities"


def test_several_owners_share_the_block_one_record_each():
    _, doc = load("owners.xml")
    assert doc.issues == []
    assert len(doc.blocks) == 4  # 2 rows, 1 footnote, remarks
    assert len(doc.trades) == 4
    assert [(t.block_seq, t.insider_name) for t in doc.trades] == [
        (0, "Lindqvist Sam"),
        (0, "Lindqvist Family Partners LP"),
        (1, "Lindqvist Sam"),
        (1, "Lindqvist Family Partners LP"),
    ]
    assert doc.trades[0].relationship == "Director; 10% Owner"
    assert doc.trades[1].relationship == "Other (Member of 10% group)"
    assert {t.shares for t in doc.trades if t.block_seq == 0} == {Decimal("400")}
    owners = [r[1] for r in doc.blocks[0].table_data["rows"] if r[0] == "Reporting owner"]
    assert len(owners) == 2 and owners[0].startswith("Lindqvist Sam (CIK 0009990003)")


def test_price_given_only_by_footnote_is_none():
    _, doc = load("owners.xml")
    assert doc.trades[0].price is None
    assert doc.trades[2].price == Decimal("31.00")
    rows = table_rows(doc.blocks[0])
    assert rows["Price per share"] == "[F1]"
    assert "weighted average" in rows["Footnote F1"]


def test_plan_box_true_false_and_absent():
    _, yes = load("trades.xml")
    _, no = load("owners.xml")
    _, absent = load("derivative.xml")
    assert {t.plan_10b5_1 for t in yes.trades} == {True}
    assert {t.plan_10b5_1 for t in no.trades} == {False}
    assert {t.plan_10b5_1 for t in absent.trades} == {None}  # absent is not False
    assert table_rows(yes.blocks[0])["Rule 10b5-1 plan box"] == "Yes"
    assert table_rows(no.blocks[0])["Rule 10b5-1 plan box"] == "No"
    assert "Rule 10b5-1 plan box" not in table_rows(absent.blocks[0])
    assert "Rule 10b5-1 plan box | Yes" in yes.blocks[0].text


def test_blank_or_unrecognised_plan_box_is_none():
    content = (FIXTURES / "trades.xml").read_bytes()
    blank = read_form4(content.replace(b"<aff10b5One>1<", b"<aff10b5One><"))
    assert blank.issues == [] and {t.plan_10b5_1 for t in blank.trades} == {None}
    odd = read_form4(content.replace(b"<aff10b5One>1<", b"<aff10b5One>maybe<"))
    assert {t.plan_10b5_1 for t in odd.trades} == {None}
    assert len(odd.issues) == 1 and "aff10b5One is 'maybe'" in odd.issues[0]
    resolve_anchor(content, odd.issues[0].partition(": ")[0])


def test_original_submission_date_of_an_amendment():
    _, amendment = load("amendment.xml")
    assert {t.original_submitted for t in amendment.trades} == {date(2025, 3, 14)}
    _, original = load("trades.xml")
    assert {t.original_submitted for t in original.trades} == {None}


def test_a_date_in_another_format_is_reported_not_guessed():
    content = (FIXTURES / "trades.xml").read_bytes()
    content = content.replace(b"<value>2025-03-10</value>", b"<value>03/10/2025</value>")
    content = content.replace(b"<value>2025-03-12</value>", b"<value>2025-02-30</value>")
    doc = read_form4(content)
    assert doc.trades[0].trade_date is None and doc.trades[1].trade_date is None
    assert len(doc.issues) == 2
    assert "not a date: '03/10/2025'" in doc.issues[0]
    assert "not a date: '2025-02-30'" in doc.issues[1]
    for issue in doc.issues:
        resolve_anchor(content, issue.partition(": ")[0])
    amended = (
        (FIXTURES / "amendment.xml")
        .read_bytes()
        .replace(b"2025-03-14</dateOf", b"14 March</dateOf")
    )
    doc = read_form4(amended)
    assert doc.trades[0].original_submitted is None
    assert "not a date: '14 March'" in doc.issues[0]


def test_remarks_block():
    _, doc = load("owners.xml")
    remarks = doc.blocks[-1]
    assert (remarks.kind, remarks.section, remarks.text) == (
        "paragraph", "Remarks", "Filed jointly by the reporting owners.",
    )  # fmt: skip


def test_amendment():
    _, doc = load("amendment.xml")
    assert doc.issues == []
    rows = table_rows(doc.blocks[0])
    assert rows["Form"] == "4/A"
    assert rows["Amends filing submitted"] == "2025-03-14"
    assert len(doc.trades) == 1


@pytest.mark.parametrize("name", ["trades.xml", "derivative.xml", "owners.xml", "amendment.xml"])
def test_every_anchor_resolves_to_the_element_it_describes(name):
    content, doc = load(name)
    for block in doc.blocks:
        el = resolve_anchor(content, block.anchor)
        if block.kind == "table":
            assert el.tag.startswith(("nonDerivative", "derivative"))
        else:
            assert el.tag in ("footnote", "remarks")


def test_unrecognised_things_are_reported_with_their_anchor():
    content = (FIXTURES / "trades.xml").read_bytes()
    content = content.replace(b"<value>21.50</value>", b"<value>1,000</value><extra/>")
    content = content.replace(b"<transactionCode>S<", b"<transactionCode>?<")
    content = content.replace(b"</nonDerivativeTable>", b"<mystery/></nonDerivativeTable>")
    doc = read_form4(content)
    assert doc.trades[0].price is None
    assert doc.trades[1].code is None
    assert len(doc.issues) == 4
    assert all(issue.startswith("/*[1]/*[") for issue in doc.issues)
    for issue in doc.issues:
        resolve_anchor(content, issue.partition(": ")[0])
    text = "\n".join(doc.issues)
    for part in ("not a number: '1,000'", "'?'", "unknown element 'extra'", "'mystery'"):
        assert part in text


def test_footnote_that_is_not_defined_is_reported():
    content = (FIXTURES / "trades.xml").read_bytes().replace(b'id="F1"/>', b'id="F9"/>')
    doc = read_form4(content)
    assert any("footnote 'F9' is not defined" in issue for issue in doc.issues)
    assert table_rows(doc.blocks[1])["Shares"] == "250 [F9]"


def test_malformed_and_foreign_documents_raise_value_error():
    with pytest.raises(ValueError, match="well-formed"):
        read_form4((FIXTURES / "malformed.xml").read_bytes())
    with pytest.raises(ValueError, match="not an ownership document"):
        read_form4(b"<html/>")
    with pytest.raises(ValueError, match="issuer"):
        read_form4(b"<ownershipDocument/>")


def test_entities_are_not_resolved():
    content = (FIXTURES / "trades.xml").read_bytes()
    content = content.replace(
        b"<ownershipDocument>",
        b'<!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><ownershipDocument>',
    ).replace(b"Sold under", b"&x; Sold under")
    doc = read_form4(content)
    assert "root:" not in doc.blocks[-1].text


def test_many_siblings_get_their_anchors_in_linear_time():
    import time

    content = (FIXTURES / "trades.xml").read_bytes().decode()
    n = 20000
    notes = "".join(f'<footnote id="N{i}">note {i}</footnote>' for i in range(n))
    content = content.replace("</footnotes>", notes + "</footnotes>").encode()
    start = time.perf_counter()
    doc = read_form4(content)
    elapsed = time.perf_counter() - start
    last = doc.blocks[-1]
    assert last.text == f"N{n - 1}: note {n - 1}"
    assert "".join(resolve_anchor(content, last.anchor).itertext()) == f"note {n - 1}"
    assert elapsed < 5  # quadratic code takes tens of seconds here, linear code about a second


def test_issue_messages_cut_long_document_text():
    content = (FIXTURES / "trades.xml").read_bytes().decode()
    content = content.replace(
        "<aff10b5One>1</aff10b5One>", f"<aff10b5One>{'x' * 5000}</aff10b5One>"
    )
    doc = read_form4(content.encode())
    assert doc.issues and all(len(i) < 400 for i in doc.issues)

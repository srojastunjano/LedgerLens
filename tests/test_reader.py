from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ledgerlens.models import ParsedDocument
from ledgerlens.reader import fixed_layout, read_html, resolve_anchor
from ledgerlens.reader import html as html_module
from ledgerlens.reader.ixbrl import local

FIXTURES = Path(__file__).parent / "fixtures" / "reader"


@pytest.fixture(scope="module")
def mini():
    content = (FIXTURES / "mini_10q.xhtml").read_bytes()
    return content, read_html(content)


def figure(doc: ParsedDocument, concept, **where):
    found = [
        f for f in doc.figures
        if f.concept == concept and all(getattr(f, k) == v for k, v in where.items())
    ]  # fmt: skip
    assert len(found) == 1, found
    return found[0]


def snippet(facts: str, contexts: str = "", units: str = "") -> bytes:
    """A tiny inline XBRL document around some facts."""
    return f"""<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
 xmlns:ixt="http://www.xbrl.org/inlineXBRL/transformation/2020-02-12"
 xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
 xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
<body><div style="display:none"><ix:header><ix:resources>
<xbrli:context id="inst"><xbrli:period>
<xbrli:instant>2025-12-31</xbrli:instant></xbrli:period></xbrli:context>
{contexts}
<xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
{units}
</ix:resources></ix:header></div>
<p>{facts}</p></body></html>""".encode()


def fact(text, **attrs):
    base = {"name": "ex:X", "contextRef": "inst", "unitRef": "usd", "decimals": "0"} | attrs
    return (
        "<ix:nonFraction "
        + " ".join(f'{k}="{v}"' for k, v in base.items())
        + f">{text}</ix:nonFraction>"
    )


def context(id, start, end):
    return (
        f'<xbrli:context id="{id}"><xbrli:period><xbrli:startDate>{start}</xbrli:startDate>'
        f"<xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>"
    )


def test_scale_sign_and_parentheses(mini):
    _, doc = mini
    assert figure(
        doc, "us-gaap:Revenues", period_end=date(2025, 12, 31), dimensions={}, decimals=-5
    ).value == Decimal("1200000")
    assert figure(doc, "us-gaap:NetIncomeLoss", period_end=date(2025, 12, 31)).value == Decimal(
        "-56000"
    )
    assert figure(doc, "ex:Margin").value == Decimal("0.125")  # scale -2
    table = next(b for b in doc.blocks if b.kind == "table" and "Net loss" in b.text)
    # "$", "(" and ")" are joined to the number, and the spacer columns are gone
    assert table.table_data["rows"] == [
        ["", "Year ended", ""],
        ["", "2025", "2024"],
        ["Revenue", "$1,234", "$1,100"],
        ["Net loss", "$(56)", "$—"],
        ["Margin", "12.5%", "11.0%"],
        ["EPS", "$0,45", ""],
        ["Zero dash", "-", ""],
    ]
    assert "Net loss | $(56) | $—" in table.text


def test_comma_decimal_and_dash_formats(mini):
    _, doc = mini
    eps = figure(doc, "us-gaap:EarningsPerShareBasic")
    assert eps.value == Decimal("-0.45")
    assert eps.unit == "USD/shares"
    assert (
        figure(doc, "us-gaap:NetIncomeLoss", period_end=date(2024, 12, 31)).value == 0
    )  # fixed-zero
    assert figure(doc, "ex:Other").value == 0  # zerodash
    assert figure(doc, "us-gaap:NetIncomeLoss", period_end=date(2024, 12, 31)).decimals == -3


def test_periods_units_and_decimals(mini):
    _, doc = mini
    shares = figure(doc, "dei:EntityCommonStockSharesOutstanding")
    assert (shares.period_start, shares.period_end, shares.unit, shares.decimals) == (
        None,
        date(2025, 12, 31),
        "shares",
        0,
    )
    revenue = figure(doc, "us-gaap:Revenues", period_end=date(2025, 12, 31), decimals=-5)
    assert (revenue.period_start, revenue.period_end, revenue.unit) == (
        date(2025, 1, 1),
        date(2025, 12, 31),
        "USD",
    )
    assert figure(doc, "ifrs-full:Revenue").unit == "GBP"  # nothing here is SEC specific
    assert (
        figure(
            doc,
            "us-gaap:Revenues",
            dimensions={"us-gaap:StatementBusinessSegmentsAxis": "ex:MedTechMember"},
        ).decimals
        is None
    )  # INF
    assert all(f.method == "xbrl" and f.label is None for f in doc.figures)


def test_dimensions(mini):
    _, doc = mini
    segment = figure(
        doc,
        "us-gaap:Revenues",
        dimensions={"us-gaap:StatementBusinessSegmentsAxis": "ex:MedTechMember"},
    )
    assert segment.value == 7
    assert figure(doc, "ex:Sites").dimensions == {"ex:SiteAxis": "42"}  # typed member
    assert figure(doc, "ex:Sites").unit == "Site"
    assert figure(doc, "ex:Margin").dimensions == {}


def test_nested_facts(mini):
    _, doc = mini
    outer, inner = figure(doc, "ex:Outer"), figure(doc, "ex:Inner")
    assert outer.value == inner.value == 5
    assert outer.block_seq != inner.block_seq
    assert doc.blocks[outer.block_seq].parent_seq == doc.blocks[inner.block_seq].parent_seq


def test_hidden_facts_get_their_own_anchor_and_no_parent(mini):
    content, doc = mini
    hidden = figure(doc, "dei:EntityCommonStockSharesOutstanding")
    block = doc.blocks[hidden.block_seq]
    assert hidden.value == 1000
    assert (block.kind, block.anchor, block.parent_seq, block.section) == (
        "fact",
        "#hid1",
        None,
        None,
    )
    assert (
        resolve_anchor(content, block.anchor).get("name")
        == "dei:EntityCommonStockSharesOutstanding"
    )


def test_nil_facts_are_skipped_without_an_issue(mini):
    _, doc = mini
    assert not any(f.concept == "ex:Nil" for f in doc.figures)
    assert not any("Nil" in issue for issue in doc.issues)


def test_unknown_format_goes_to_issues_with_its_anchor(mini):
    content, doc = mini
    assert not any(f.concept == "ex:Odd" for f in doc.figures)
    assert len(doc.issues) == 1
    anchor, _, message = doc.issues[0].partition(": ")
    assert anchor == "#f-odd" and "ixt:num-unit-decimal" in message
    assert resolve_anchor(content, anchor).get("name") == "ex:Odd"


@pytest.mark.parametrize(
    "xml, message",
    [
        (fact("1,234"), "not a number"),  # no format, so no separators
        (fact("-5"), "not a number"),  # the sign belongs in the sign attribute
        (fact("5", scale="x"), "scale"),
        (fact("5", sign="+"), "unknown sign"),
        (fact("5", contextRef="nope"), "unknown context"),
        (fact("5", unitRef="nope"), "unknown unit"),
        (fact("5", format="ixt:zerodash"), "not a dash"),
        (fact("1.234,5", format="ixt:num-dot-decimal"), "not a number in format"),
    ],
)
def test_facts_that_are_not_understood_are_reported_never_guessed(xml, message):
    doc = read_html(snippet(xml))
    assert doc.figures == []
    assert len(doc.issues) == 1 and message in doc.issues[0]


def test_number_formats():
    doc = read_html(
        snippet(
            fact("1,234.5", format="ixt:num-dot-decimal", name="ex:A")
            + fact("1.234,5", format="ixt:numcommadecimal", name="ex:B")
            + fact("1 234,5", format="ixt:num-comma-decimal", name="ex:C")
            + fact("twenty-one", format="ixt-sec:numwordsen", name="ex:D")
            + fact("none", format="ixt-sec:numwordsen", name="ex:E")
            + fact("12", scale="3", sign="-", name="ex:F")
            + fact("5", scale="-1", name="ex:G")
        )
    )
    assert doc.issues == []
    values = {f.concept: f.value for f in doc.figures}
    assert values == {
        "ex:A": Decimal("1234.5"),
        "ex:B": Decimal("1234.5"),
        "ex:C": Decimal("1234.5"),
        "ex:D": 21,
        "ex:E": 0,
        "ex:F": -12000,
        "ex:G": Decimal("0.5"),
    }


def test_context_end_dates_are_inclusive_and_midnight_timestamps_end_the_day_before():
    contexts = (
        context("plain", "2025-01-01", "2025-12-31")
        + context("midnight", "2025-01-01T00:00:00", "2026-01-01T00:00:00")
        + context("midnight24", "2025-01-01T00:00:00", "2025-12-31T24:00:00")
        + context("afternoon", "2025-01-01", "2025-12-31T15:00:00")
        + context("start24", "2024-12-31T24:00:00", "2025-12-31")
        + '<xbrli:context id="instant-midnight"><xbrli:period>'
        + "<xbrli:instant>2026-01-01T00:00:00</xbrli:instant></xbrli:period></xbrli:context>"
    )
    refs = ["plain", "midnight", "midnight24", "afternoon", "start24", "instant-midnight"]
    doc = read_html(
        snippet(
            "".join(fact(i, contextRef=r, name=f"ex:{r}") for i, r in enumerate(refs)), contexts
        )
    )
    assert doc.issues == []
    periods = {f.concept: (f.period_start, f.period_end) for f in doc.figures}
    for r in refs[:-2]:
        assert periods[f"ex:{r}"] == (date(2025, 1, 1), date(2025, 12, 31)), r
    assert periods["ex:instant-midnight"] == (None, date(2025, 12, 31))


def test_bad_context_goes_to_issues():
    contexts = context("backwards", "2025-12-31", "2025-01-01") + (
        '<xbrli:context id="forever"><xbrli:period><xbrli:forever/></xbrli:period></xbrli:context>'
    )
    doc = read_html(
        snippet(fact("1", contextRef="backwards") + fact("1", contextRef="forever"), contexts)
    )
    assert doc.figures == [] and len(doc.issues) == 2


def test_every_anchor_resolves_to_the_element_it_describes(mini):
    content, doc = mini
    for block in doc.blocks:
        el = resolve_anchor(content, block.anchor)
        if block.kind == "fact":
            assert local(el) == "nonFraction"
            assert block.text == " ".join("".join(el.itertext()).split())
        if block.kind == "table":
            assert local(el) == "table"
    anchors = [b.anchor for b in doc.blocks]
    assert any(a.startswith("#") for a in anchors) and any(a.startswith("/*[1]") for a in anchors)
    with pytest.raises(LookupError):
        resolve_anchor(content, "#nope")


def test_duplicate_ids_fall_back_to_a_path():
    content = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        b'<p id="a">One</p><p id="a">Two</p></body></html>'
    )
    doc = read_html(content)
    assert [b.anchor for b in doc.blocks] == ["/*[1]/*[1]/*[1]", "/*[1]/*[1]/*[2]"]
    assert resolve_anchor(content, doc.blocks[1].anchor).text == "Two"


def test_layout_tables_become_paragraphs(mini):
    _, doc = mini
    texts = {b.text: b.kind for b in doc.blocks}
    assert texts["• First bullet"] == texts["• Second bullet"] == "paragraph"  # a table of bullets
    assert texts["Page 3"] == "paragraph"  # a page footer
    assert texts["Item 2. Properties"] == "heading"  # a heading laid out in two cells
    assert not any(
        "bullet" in b.text or "Page 3" in b.text for b in doc.blocks if b.kind == "table"
    )


def test_contents_page_is_not_a_section(mini):
    _, doc = mini
    headings = [b.text for b in doc.blocks if b.kind == "heading"]
    assert headings == [
        "Contents",
        "PART I. FINANCIAL INFORMATION",
        "ITEM 1. BUSINESS",
        "Item 1A. Risk Factors",
        "Item 2. Properties",
        "Results",
    ]
    contents = next(b for b in doc.blocks if b.kind == "table" and "Item 1A." in b.text)
    assert contents.section == "Contents"  # not "Item 1. Business"
    assert next(b for b in doc.blocks if b.text == "Item 2. Properties 5").kind == "paragraph"


def test_sections_are_heading_paths(mini):
    _, doc = mini
    by_text = {b.text: b.section for b in doc.blocks}
    assert by_text["ITEM 1. BUSINESS"] == "Part I. Financial Information > Item 1. Business"
    assert by_text["Risks exist."] == "Part I. Financial Information > Item 1A. Risk Factors"
    assert by_text["We lease offices."] == "Part I. Financial Information > Item 2. Properties"
    assert by_text["Results"] == "Part I. Financial Information > Item 2. Properties > Results"
    assert by_text["UNITED STATES SECURITIES AND EXCHANGE COMMISSION"] is None
    assert [b.page for b in doc.blocks] == [None] * len(doc.blocks)


def test_fact_blocks_point_at_the_table_or_paragraph_holding_them(mini):
    _, doc = mini
    assert [b.seq for b in doc.blocks] == list(range(len(doc.blocks)))
    for f in doc.figures:
        fact_block = doc.blocks[f.block_seq]
        assert fact_block.kind == "fact"
    for b in doc.blocks:
        if b.kind == "fact" and b.parent_seq is not None:
            parent = doc.blocks[b.parent_seq]
            assert parent.kind in ("paragraph", "table", "heading")
            assert parent.seq < b.seq and parent.section == b.section
        elif b.kind != "fact":
            assert b.parent_seq is None
    rev = doc.blocks[figure(doc, "us-gaap:Revenues", period_end=date(2024, 12, 31)).block_seq]
    assert doc.blocks[rev.parent_seq].kind == "table"
    sentence = doc.blocks[figure(doc, "ex:Margin").block_seq]
    assert (
        doc.blocks[sentence.parent_seq].text == "We sold 1.2 million of widgets. Margin was 12.5%."
    )


def test_every_visible_word_is_in_a_block(mini):
    _, doc = mini
    text = " ".join(b.text for b in doc.blocks if b.kind != "fact")
    for word in [
        "UNITED",
        "Contents",
        "widgets",
        "Risks exist.",
        "Year ended",
        "Zero dash",
        "Nested:",
    ]:
        assert word in text
    assert (
        "mini" not in text and "1,000" not in text
    )  # the title and the hidden fact are not visible


def test_plain_html_is_read_and_line_breaks_stay_inside_paragraphs():
    doc = read_html((FIXTURES / "legacy.html").read_bytes())
    assert [(b.kind, b.text) for b in doc.blocks][:2] == [
        ("paragraph", "Sales rose 5% to $10 million"),
        ("paragraph", "Second paragraph"),
    ]
    assert doc.blocks[2].kind == "table" and doc.issues == []


def test_tags_in_html_that_is_not_xml_are_reported_not_dropped():
    doc = read_html(
        b"<html><body><p>5&nbsp;<ix:nonFraction name='a'>5</ix:nonFraction></p></body></html>"
    )
    assert doc.figures == [] and len(doc.issues) == 1 and "ignored" in doc.issues[0]


def test_external_entities_are_not_read(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET")
    content = (
        f'<?xml version="1.0"?><!DOCTYPE html [<!ENTITY x SYSTEM "file://{secret}">]>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>before &x; after</p></body></html>'
    ).encode()
    assert "TOP-SECRET" not in " ".join(b.text for b in read_html(content).blocks)


def table_cells(cell_html: str) -> list[str]:
    """The cells of the first row of a two-row data table whose first cell holds cell_html."""
    page = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">'
        f"<body><table><tr><td>{cell_html}</td><td>$ 5</td></tr>"
        "<tr><td>Label</td><td>7</td></tr></table></body></html>"
    )
    return read_html(page.encode()).blocks[0].table_data["rows"][0]


@pytest.mark.parametrize(
    "cell, expected",
    [
        ("<div>December 31,</div><div>2025</div>", "December 31, 2025"),
        ("<p>Net</p><p>sales</p>", "Net sales"),
        ("<div>Net<ul><li>one</li><li>two</li></ul>sales</div>", "Net one two sales"),
        ("<table><tr><td>A</td><td>B</td></tr><tr><td>C</td></tr></table>", "A B C"),
        ("<div>Total</div>revenue", "Total revenue"),
    ],
)
def test_block_elements_in_a_cell_are_separated_by_a_space(cell, expected):
    assert table_cells(cell)[0] == expected


@pytest.mark.parametrize(
    "cell",
    [
        "<span>Rev</span><span>enue</span>",
        "<b>Rev</b><a href='#x'>en</a><ix:nonNumeric name='a:b'>ue</ix:nonNumeric>",
        '<div style="display:inline">Rev</div><div style="display: inline">enue</div>',
    ],
)
def test_inline_elements_in_a_cell_join_without_a_space(cell):
    assert table_cells(cell)[0] == "Revenue"


def test_text_around_a_tagged_number_keeps_its_value_and_display():
    number = fact("1,234", format="ixt:num-dot-decimal")
    doc = read_html(
        snippet(
            f"<table><tr><td><div>Net</div><div>{number}</div></td><td>x</td></tr>"
            "<tr><td>y</td><td>z</td></tr></table>"
        )
    )
    table, fact_block = doc.blocks[0], doc.blocks[1]
    assert table.table_data["rows"][0][0] == "Net 1,234"
    assert fact_block.text == "1,234" and doc.figures[0].value == 1234


def test_display_inline_blocks_stay_in_the_paragraph():
    doc = read_html(
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body><div>'
        b'<div style="display:inline">Rev</div><div style="display:inline;color:red">enue</div>'
        b"</div></body></html>"
    )
    assert [b.text for b in doc.blocks] == ["Revenue"]


# --- fixed-layout documents: one positioned element per printed line

BODY = "The quick brown fox jumps over the lazy dog while the company reports its results for the "


def seg(left, text, bold=False, size=10):
    weight = "bold" if bold else "normal"
    return (
        f'<font style="font-size:{size}pt;font-weight:{weight};left:{left}pt;position:absolute;'
        f'white-space:pre">{text}</font>'
    )


def row(top, *segments):
    return f'<div style="position:absolute;top:{top}pt;width:612pt">{"".join(segments)}</div>'


def page(*rows):
    return '<div style="position:relative;width:612pt;height:792pt">' + "".join(rows) + "</div>"


def fixed_doc(*pages):
    return ("<html><body>" + "".join(pages) + "</body></html>").encode()


@pytest.fixture
def few_positioned(monkeypatch):
    """The tests use small documents, so a document needs only a few positioned elements."""
    monkeypatch.setattr(fixed_layout, "MIN_ABSOLUTE", 3)


def test_a_few_positioned_elements_are_not_a_fixed_layout():
    doc = read_html(fixed_doc(page(row(72, seg(72, BODY)), row(84, seg(72, "second line")))))
    assert [b.text for b in doc.blocks] == [BODY.strip(), "second line"]  # one block per element
    assert [b.page for b in doc.blocks] == [None, None]


def test_lines_of_a_paragraph_become_one_block_and_a_gap_starts_the_next(few_positioned):
    doc = read_html(
        fixed_doc(
            page(
                row(72, seg(72, BODY)),
                row(84, seg(72, "nine months ended.")),
                row(105, seg(72, "Next paragraph starts here and it is long enough to be one.")),
            )
        )
    )
    assert [b.text for b in doc.blocks] == [
        BODY + "nine months ended.",
        "Next paragraph starts here and it is long enough to be one.",
    ]
    assert [b.page for b in doc.blocks] == [1, 1]


def test_multi_line_headings_and_their_sections(few_positioned):
    doc = read_html(
        fixed_doc(
            page(
                row(
                    72,
                    seg(
                        72,
                        "Risks related to unstable, malicious or arbitrary legal regimes and ",
                        bold=True,
                    ),
                ),
                row(84, seg(72, "authorities.", bold=True)),
                row(105, seg(72, BODY)),
                row(117, seg(72, "end of it.")),
            )
        )
    )
    heading, paragraph = doc.blocks
    assert heading.kind == "heading"
    assert (
        heading.text
        == "Risks related to unstable, malicious or arbitrary legal regimes and authorities."
    )
    assert paragraph.section == heading.text


def test_a_hyphenated_word_at_a_line_end_gets_no_space(few_positioned):
    doc = read_html(
        fixed_doc(
            page(row(72, seg(72, BODY + "anti-")), row(84, seg(72, "satellite weapons exist.")))
        )
    )
    assert doc.blocks[0].text == BODY + "anti-satellite weapons exist."


def test_words_split_across_segments_are_joined_by_position(few_positioned):
    # "Incre" ends exactly where "ase" starts; "capacity" is a word away from "the".
    before = BODY + "Incre"
    first = seg(72, before)
    from ledgerlens.reader.fixed_layout import Seg

    end = 72 + Seg(0, 0, before, None).width()
    rest = Seg(0, 0, "ase the", None).width()
    doc = read_html(
        fixed_doc(page(row(72, first, seg(end, "ase the"), seg(end + rest + 2.5, "capacity."))))
    )
    assert doc.blocks[0].text == BODY + "Increase the capacity."


def test_bullets_stay_with_their_text(few_positioned):
    doc = read_html(
        fixed_doc(
            page(
                row(72, seg(72, "•"), seg(90, "First point " + BODY)),
                row(84, seg(90, "continues here.")),
                row(96, seg(72, "•"), seg(90, "Second point.")),
            )
        )
    )
    assert [b.text for b in doc.blocks] == [
        "• First point " + BODY + "continues here.",
        "• Second point.",
    ]


def test_a_paragraph_runs_over_a_page_break_without_the_page_furniture(few_positioned):
    def furniture(n):
        return [row(14, seg(72, "Table of Contents")), row(747, seg(300, str(n)))]

    pages = [
        page(*furniture(n), *body)
        for n, body in (
            (1, [row(700, seg(72, "Closing of the first " + BODY + "of"))]),
            (
                2,
                [
                    row(72, seg(72, "the second page ends here.")),
                    row(93, seg(72, "Another paragraph.")),
                ],
            ),
            (3, [row(72, seg(72, "Third page."))]),
        )
    ]
    doc = read_html(fixed_doc(*pages))
    assert [b.text for b in doc.blocks] == [
        "Closing of the first " + BODY + "of the second page ends here.",
        "Another paragraph.",
        "Third page.",
    ]
    assert [b.page for b in doc.blocks] == [1, 2, 3]
    assert not any("Table of Contents" in b.text for b in doc.blocks)


def test_a_table_is_read_in_its_place_on_the_page(few_positioned):
    table = (
        '<div style="position:absolute;top:200pt;width:612pt">'
        "<table><tr><td>Revenue</td><td>5</td></tr>"
        "<tr><td>Cost</td><td>3</td></tr></table></div>"
    )
    doc = read_html(
        fixed_doc(page(row(72, seg(72, "Before the table.")), table, row(400, seg(72, "After."))))
    )
    assert [b.kind for b in doc.blocks] == ["paragraph", "table", "paragraph"]
    assert doc.blocks[1].page == 1


def test_two_columns_are_read_one_after_the_other(few_positioned):
    left = [f"left column line {i} with some more words." for i in range(8)]
    right = [f"right column line {i} with some more words." for i in range(8)]
    rows = [
        row(72 + 12 * i, seg(72, a), seg(320, b))
        for i, (a, b) in enumerate(zip(left, right, strict=True))
    ]
    doc = read_html(fixed_doc(page(row(40, seg(72, "Full width title", bold=True)), *rows)))
    texts = [b.text for b in doc.blocks]
    assert texts[0] == "Full width title"
    assert texts[1].startswith("left column line 0") and texts[1].endswith("more words.")
    assert "left column line 7" in texts[1] and "right" not in texts[1]
    assert texts[2].startswith("right column line 0") and "right column line 7" in texts[2]


def test_fixed_layout_anchors_resolve_and_point_at_the_first_line(few_positioned):
    content = fixed_doc(page(row(72, seg(72, BODY)), row(84, seg(72, "second line."))))
    doc = read_html(content)
    el = resolve_anchor(content, doc.blocks[0].anchor)
    assert "".join(el.itertext()) == BODY


def test_italic_and_underlined_lines_are_sub_headings_and_a_rare_style_ranks_lowest(few_positioned):
    def underlined(top, text):
        return (
            f'<div style="position:absolute;top:{top}pt"><font style="font-size:10pt;'
            f'text-decoration:underline;left:72pt;position:absolute">{text}</font></div>'
        )

    rows = [row(30, seg(72, "One-off cover heading", bold=True, size=14))]
    for n in range(3):  # a style used three times is a real level; the cover heading is not
        top = 72 + 100 * n
        rows += [
            row(top, seg(72, f"Chapter {n}", bold=True)),
            underlined(top + 21, f"Sub heading {n}"),
            row(top + 42, seg(72, "Body of the section ends here.")),
        ]
    doc = read_html(fixed_doc(page(*rows)))
    sections = [b.section for b in doc.blocks if b.text.startswith("Body")]
    assert sections == [f"Chapter {n} > Sub heading {n}" for n in range(3)]
    assert doc.blocks[0].section == "One-off cover heading"


# --- rowspan

XHTML = '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">'


def table_rows(inner: str) -> list:
    doc = read_html((XHTML + f"<body><table>{inner}</table></body></html>").encode())
    return next(b for b in doc.blocks if b.kind == "table").table_data["rows"]


def test_a_cell_spanning_rows_keeps_every_value_under_its_heading():
    rows = table_rows(
        "<tr><td>Name</td><td>Year</td><td>Salary</td></tr>"
        '<tr><td rowspan="3">J. Duato, CEO</td><td>2025</td><td>100</td></tr>'
        "<tr><td>2024</td><td>90</td></tr><tr><td>2023</td><td>80</td></tr>"
    )
    # The name is repeated for each year it covers, because it is a label.
    assert rows == [
        ["Name", "Year", "Salary"],
        ["J. Duato, CEO", "2025", "100"],
        ["J. Duato, CEO", "2024", "90"],
        ["J. Duato, CEO", "2023", "80"],
    ]


def test_a_value_spanning_rows_is_not_repeated_as_if_reported_again():
    rows = table_rows(
        "<tr><td>Item</td><td>Total</td><td>Part</td></tr>"
        '<tr><td>A</td><td rowspan="2">500</td><td>200</td></tr><tr><td>B</td><td>300</td></tr>'
    )
    assert rows == [["Item", "Total", "Part"], ["A", "500", "200"], ["B", "", "300"]]


def test_rowspan_with_colspan_occupies_both():
    rows = table_rows(
        '<tr><td rowspan="2" colspan="2">Region</td><td>2025</td></tr><tr><td>7</td></tr>'
        "<tr><td>North</td><td>x</td><td>9</td></tr>"
    )
    assert rows == [["Region", "", "2025"], ["Region", "", "7"], ["North", "x", "9"]]


def test_rowspan_zero_and_too_large_values_stop_at_the_end_of_the_table():
    rows = table_rows(
        '<tbody><tr><td rowspan="0">Group</td><td>1</td></tr><tr><td>2</td></tr>'
        "<tr><td>3</td></tr></tbody>"
        '<tbody><tr><td rowspan="99999999999">Other</td><td>4</td></tr><tr><td>5</td></tr></tbody>'
    )
    assert rows == [
        ["Group", "1"],
        ["Group", "2"],
        ["Group", "3"],
        ["Other", "4"],
        ["Other", "5"],
    ]


def test_rowspan_does_not_cross_a_row_group():
    doc = (
        "<thead><tr><td>Name</td><td>Year</td></tr></thead>"
        '<tbody><tr><td rowspan="5">Ann</td><td>1</td></tr><tr><td>2</td></tr></tbody>'
        "<tbody><tr><td>3</td><td>4</td></tr></tbody>"
    )
    assert table_rows(doc) == [["Name", "Year"], ["Ann", "1"], ["Ann", "2"], ["3", "4"]]


def test_a_tagged_value_in_a_spanning_cell_stays_one_figure():
    inner = (
        "<tr><td>Label</td><td>Value</td></tr>"
        f'<tr><td rowspan="2">{fact("5", name="ex:A")}</td><td>x</td></tr><tr><td>y</td></tr>'
    )
    doc = read_html(snippet(f"<table>{inner}</table>"))
    assert [f.concept for f in doc.figures] == ["ex:A"]
    table = next(b for b in doc.blocks if b.kind == "table")
    assert table.table_data["rows"] == [["Label", "Value"], ["5", "x"], ["", "y"]]


def test_a_percent_sign_in_its_own_cell_joins_a_number_in_parentheses():
    assert table_rows(
        "<tr><td>Change</td><td>(4.7)</td><td>%</td></tr><tr><td>a</td><td>b</td></tr>"
    )[0] == [
        "Change",
        "(4.7)%",
    ]


# --- decoding of HTML that is not XML


@pytest.mark.parametrize(
    "content, expected",
    [
        (b"<html><body><p>Smith\xe2\x80\x99s</p></body></html>", "Smith’s"),  # UTF-8, no charset
        (b"<html><body><p>Smith\x92s</p></body></html>", "Smith’s"),  # not UTF-8: windows-1252
        (
            b'<html><head><meta charset="iso-8859-1"></head><body><p>Smith\x92s</p></body></html>',
            "Smith’s",
        ),  # declared latin-1 means windows-1252
        (
            b'<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
            b"</head><body><p>Caf\xc3\xa9 \xe2\x80\x94 x</p></body></html>",
            "Café — x",
        ),
        (b"\xef\xbb\xbf<html><body><p>Caf\xc3\xa9</p></body></html>", "Café"),
        (b"<html><body><p>Caf&eacute;&nbsp;x</p></body></html>", "Café x"),
    ],
)
def test_html_that_is_not_xml_is_decoded_deliberately(content, expected):
    assert [b.text for b in read_html(content).blocks] == [expected]


def test_anchors_still_resolve_in_decoded_html():
    content = b"<html><body><p>one</p><p>Smith\x92s</p></body></html>"
    block = read_html(content).blocks[1]
    assert "".join(resolve_anchor(content, block.anchor).itertext()) == "Smith’s"


# --- numbered notes and statement titles


def page_of(*lines) -> bytes:
    """Divs: (text, bold) or just text."""
    body = ""
    for line in lines:
        text, bold = line if isinstance(line, tuple) else (line, False)
        style = ' style="font-weight:700"' if bold else ""
        body += f"<div{style}>{text}</div>"
    return (XHTML + f"<body>{body}</body></html>").encode()


def sections(doc, *texts):
    return [next(b.section for b in doc.blocks if b.text == t) for t in texts]


def test_numbered_notes_rank_above_sub_headings():
    doc = read_html(
        page_of(
            ("Item 8. Financial statements", True),
            ("1. Summary of significant accounting policies", True),
            ("Annual closing date", True),
            "Text one.",
            ("2. Cash, cash equivalents and current marketable securities", True),
            "Text two.",
            ("8. Income taxes", True),  # out of order: not a note, and not a heading either
            "Text eight.",
            ("3. Inventories", True),
            ("Valuation", True),
            "Text three.",
        )
    )
    item = "Item 8. Financial statements > "
    cash = "2. Cash, cash equivalents and current marketable securities"
    assert sections(doc, "Text one.", "Text two.", "Text eight.", "Text three.") == [
        item + "1. Summary of significant accounting policies > Annual closing date",
        item + cash,
        item + cash,
        item + "3. Inventories > Valuation",
    ]


def test_note_n_dash_titles_rank_above_sub_headings():
    doc = read_html(
        page_of(
            ("Note 1 - Nature of Business", True),
            ("Description of Business", True),
            "Text one.",
            ("Note 2 - Summary of Policies", True),
            "Text two.",
        )
    )
    assert sections(doc, "Text one.", "Text two.") == [
        "Note 1 - Nature of Business > Description of Business",
        "Note 2 - Summary of Policies",
    ]


def test_bold_numbered_list_items_and_captions_are_not_notes():
    doc = read_html(
        page_of(
            ("Item 8. Financial statements", True),
            ("1. Summary of policies", True),
            ("2. Cash", True),
            ("Valuation", True),
            ("1. First step of a procedure", True),  # a list inside note 2
            "Step text.",
            ("Table 3. Fair values", True),
            "Caption text.",
            ("2025 results", True),
            "Results text.",
        )
    )
    assert sections(doc, "Step text.", "Caption text.", "Results text.") == [
        "Item 8. Financial statements > 2. Cash > Valuation",  # "1." is not note 3
        "Item 8. Financial statements > 2. Cash > Table 3. Fair values",
        "Item 8. Financial statements > 2. Cash > Table 3. Fair values",
    ]
    assert [b.kind for b in doc.blocks if b.text.startswith("2025")] == ["paragraph"]


def test_a_statement_title_with_its_period_line_is_a_heading():
    title = (
        "Acme and subsidiaries consolidated balance sheets At December 28, 2025 "
        "and December 29, 2024 (Dollars in Millions Except Share and Per Share Data) (Note 1)"
    )
    doc = read_html(
        page_of(
            ("Item 8. Financial statements", True),
            title,
            "Body of the statement.",
            "Consolidated balance sheets at end of fiscal years 2025 and 2024",
        )
    )
    assert next(b for b in doc.blocks if b.text == title).kind == "heading"
    assert sections(doc, "Body of the statement.") == [f"Item 8. Financial statements > {title}"]
    last = doc.blocks[-1]
    assert last.kind == "paragraph"  # an index entry has no amounts line


# --- limits for broken or hostile files


@pytest.mark.parametrize(
    "attrs",
    [
        {"decimals": "-200000"},
        {"decimals": "31"},
        {"decimals": "-31"},
        {"scale": "1000"},
        {"scale": "-31"},
        {"scale": "99999999999999999999"},
        {"decimals": "9" * 400},
    ],
)
def test_absurd_decimals_and_scale_are_issues_never_stored(attrs):
    doc = read_html(snippet(fact("5", **attrs)))
    assert doc.figures == []
    assert len(doc.issues) == 1 and len(doc.issues[0]) < 300


def test_decimals_and_scale_inside_the_range_are_kept():
    doc = read_html(
        snippet(
            fact("5", decimals="-30", name="ex:A")
            + fact("5", decimals="30", scale="30", name="ex:B")
            + fact("5", decimals="INF", scale="-30", name="ex:C")
        )
    )
    assert doc.issues == []
    assert [f.decimals for f in doc.figures] == [-30, 30, None]


def test_very_long_names_are_issues():
    long_axis = "ex:" + "A" * 400
    contexts = (
        '<xbrli:context id="axis"><xbrli:entity><xbrli:segment>'
        f'<xbrldi:explicitMember dimension="{long_axis}">ex:M</xbrldi:explicitMember>'
        "</xbrli:segment></xbrli:entity><xbrli:period><xbrli:instant>2025-12-31</xbrli:instant>"
        "</xbrli:period></xbrli:context>"
        '<xbrli:context id="member"><xbrli:entity><xbrli:segment>'
        f'<xbrldi:explicitMember dimension="ex:Axis">ex:{"M" * 400}</xbrldi:explicitMember>'
        "</xbrli:segment></xbrli:entity><xbrli:period><xbrli:instant>2025-12-31</xbrli:instant>"
        "</xbrli:period></xbrli:context>"
    )
    units = f'<xbrli:unit id="long"><xbrli:measure>ex:{"U" * 400}</xbrli:measure></xbrli:unit>'
    doc = read_html(
        snippet(
            fact("5", name="ex:" + "C" * 6000)
            + fact("5", contextRef="axis", name="ex:B")
            + fact("5", contextRef="member", name="ex:C")
            + fact("5", unitRef="long", name="ex:D")
            + fact("5", name="ex:Fine"),
            contexts,
            units,
        )
    )
    assert [f.concept for f in doc.figures] == ["ex:Fine"]
    assert len(doc.issues) == 4 and all(len(i) < 300 for i in doc.issues)


@pytest.mark.parametrize("member", ["explicitMember", "typedMember"])
def test_a_member_without_a_dimension_is_an_issue_not_a_none_key(member):
    contexts = (
        '<xbrli:context id="bad"><xbrli:entity><xbrli:segment>'
        f"<xbrldi:{member}>ex:M</xbrldi:{member}></xbrli:segment></xbrli:entity>"
        "<xbrli:period><xbrli:instant>2025-12-31</xbrli:instant></xbrli:period></xbrli:context>"
    )
    doc = read_html(snippet(fact("5", contextRef="bad") + fact("6", name="ex:Y"), contexts))
    assert [f.concept for f in doc.figures] == ["ex:Y"]
    assert len(doc.issues) == 1 and "dimension" in doc.issues[0]


def test_issue_messages_cut_long_document_text():
    doc = read_html(snippet(fact("x" * 5000, format="ixt:num-dot-decimal") + fact("y" * 5000)))
    assert doc.figures == [] and len(doc.issues) == 2
    assert all(len(i) < 300 for i in doc.issues)


def test_anchors_of_many_siblings_are_found_in_linear_time():
    import time

    n = 30000
    content = (XHTML + "<body>" + "<p>x</p>" * n + "</body></html>").encode()
    start = time.perf_counter()
    doc = read_html(content)
    elapsed = time.perf_counter() - start
    assert len(doc.blocks) == n
    assert (
        doc.blocks[0].anchor == "/*[1]/*[1]/*[1]" and doc.blocks[-1].anchor == f"/*[1]/*[1]/*[{n}]"
    )
    assert elapsed < 5  # quadratic code takes about 15 s here, linear code under 1 s


def test_a_table_over_the_limits_keeps_its_text_and_reports_it(monkeypatch):
    monkeypatch.setattr(html_module, "MAX_TABLE_CELLS", 20)
    rows = "".join(f"<tr><td>name {i}</td><td>{i}</td><td>x</td></tr>" for i in range(10))
    doc = read_html((XHTML + f"<body><p>before</p><table>{rows}</table></body></html>").encode())
    assert [b.kind for b in doc.blocks] == ["paragraph", "paragraph"]
    assert doc.blocks[1].text == " ".join(f"name {i} {i} x" for i in range(10))
    assert len(doc.issues) == 1 and "too large" in doc.issues[0]


def test_wide_spans_over_the_limits_are_reported_without_building_a_grid(monkeypatch):
    monkeypatch.setattr(html_module, "MAX_TABLE_WORK", 5000)
    rows = "".join(
        f'<tr><td colspan="1000">a{i}</td><td colspan="1000" rowspan="9">b{i}</td></tr>'
        for i in range(20)
    )
    doc = read_html((XHTML + f"<body><table>{rows}</table></body></html>").encode())
    assert len(doc.blocks) == 1 and "a19" in doc.blocks[0].text and "b0" in doc.blocks[0].text
    assert len(doc.issues) == 1 and "too large" in doc.issues[0]


def test_a_table_inside_the_limits_is_still_a_grid():
    rows = "".join(f"<tr><td>name {i}</td><td>{i}</td></tr>" for i in range(10))
    doc = read_html((XHTML + f"<body><table>{rows}</table></body></html>").encode())
    assert [b.kind for b in doc.blocks] == ["table"] and doc.issues == []


def test_a_document_nested_too_deeply_raises_a_value_error():
    content = (
        XHTML + "<body>" + "<div>" * 5000 + "x" + "</div>" * 5000 + "</body></html>"
    ).encode()
    with pytest.raises(ValueError, match="nested too deeply"):
        read_html(content)

"""Fixed-layout documents: a PDF converted to HTML, where every printed line is its own
absolutely positioned element and nothing says which lines belong together.

The layout is rebuilt from coordinates: segments of text with a position become lines, lines
become paragraphs and headings, and the pages are read in order. Real <table> elements are kept
whole and are read in their place on the page. Pure functions, no database or network.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

# A document is laid out in fixed pages when this many elements are positioned absolutely.
# Ordinary filings have a few dozen, the fixed-layout ones tens of thousands.
MIN_ABSOLUTE = 500
MAX_HEADING_LINES, MAX_HEADING_CHARS = 4, 300

# Times New Roman advance widths in thousandths of an em. The converter places every segment
# from these, so the estimated end of a segment matches the start of the next within a few
# hundredths of an em. Characters not listed count as 500.
_REGULAR = (
    " 250!333\"408#500$500%833&778'180(333)333*500+564,250-333.250/278:278;278<564=564>564?444"
    "@921A722B667C667D722E611F556G722H722I333J389K722L611M889N722O722P556Q722R667S556T611U722"
    "V722W944X722Y722Z611[333]333_500a444b500c444d500e444f333g500h500i278j278k500l278m778n500"
    "o500p500q500r333s389t278u500v500w722x500y500z444"
)
_WIDTHS = {c: 500 for c in "0123456789"}
_WIDTHS |= {m.group(1): int(m.group(2)) for m in re.finditer(r"(.)(\d+)", _REGULAR)}
_WIDTHS |= {" ": 250, "’": 333, "‘": 333, "“": 444, "”": 444,
            "•": 350, "–": 500, "—": 1000}  # fmt: skip
_BOLD = {"a": 500, "b": 556, "d": 556, "h": 556, "k": 556, "m": 833, "n": 556, "p": 556,
         "q": 556, "r": 444, "t": 333, "u": 556, "j": 333, "A": 722, "C": 722, "E": 667,
         "F": 611, "G": 778, "H": 778, "I": 389, "J": 500, "K": 778, "L": 667, "M": 944,
         "N": 722, "O": 778, "P": 611, "Q": 778, "R": 722, "T": 667, "W": 1000, "Z": 667,
         ":": 333, ";": 333, "%": 1000, "&": 833}  # fmt: skip
_ITALIC = {"a": 500, "f": 278, "k": 444, "m": 722, "r": 389, "v": 444, "w": 667, "x": 444,
           "y": 444, "z": 389, "A": 611, "B": 611, "C": 667, "F": 611, "J": 444, "K": 667,
           "L": 556, "M": 833, "N": 667, "P": 611, "R": 611, "S": 500, "T": 556, "V": 611,
           "W": 833, "X": 611, "Y": 556, "Z": 556, ":": 333, ";": 333}  # fmt: skip

_STYLE = re.compile(r"([\w-]+)\s*:\s*([^;]*)")
_POINTS = re.compile(r"^(-?[\d.]+)(pt|px)?$")
_MARKER = re.compile(r"^(•|▪|●|\(?[A-Za-z0-9]{1,3}[.)]|\([A-Za-z0-9]{1,3}\)|[-–—])$")
_RULE = re.compile(r"^[_=—-]{5,}$")  # a drawn line, such as above footnotes
_TERMINAL = '.?!:;"”’)'
_DASHES = "-‐–—"


def _style(el) -> dict:
    style = el.get("style")
    return dict(_STYLE.findall(style)) if style else {}


def _points(value) -> float:
    m = _POINTS.match(value.strip()) if value else None
    if not m:
        return 0.0
    return float(m.group(1)) * (0.75 if m.group(2) == "px" else 1.0)


def _inherited(el, name):
    """A style property from the element or its nearest ancestor that sets it."""
    while el is not None:
        value = _style(el).get(name)
        if value:
            return value.strip().lower()
        el = el.getparent()
    return None


@dataclass
class Seg:
    """A piece of text at a position: x is its left edge and y the top of its line, in points."""

    x: float
    y: float
    text: str
    el: object
    size: float = 10.0
    bold: bool = False
    italic: bool = False
    underline: bool = False
    times: bool = True

    def width(self) -> float:
        extra = _BOLD if self.bold else _ITALIC if self.italic else {}
        return sum(extra.get(c) or _WIDTHS.get(c, 500) for c in self.text) * self.size / 1000


@dataclass
class Line:
    segs: list
    page: int
    text: str
    x0: float
    x1: float
    y: float
    size: float
    bold: bool
    italic: bool
    underline: bool


@dataclass
class Para:
    """A paragraph or heading. Its block is anchored at the first segment's element."""

    text: str
    elements: list
    page: int
    size: float
    bold: bool
    italic: bool
    underline: bool
    upper: bool
    lines: int
    heading: bool = False


@dataclass
class Table:
    element: object
    page: int
    x: float = 0.0
    y: float = 0.0
    text: str = ""


def find_pages(root) -> list:
    """The page containers of a fixed-layout document, or [] for any other document."""
    if sum("absolute" in s for s in root.xpath("//@style")) < MIN_ABSOLUTE:
        return []
    pages = []
    for el in root.iter():
        st = _style(el) if isinstance(el.tag, str) else {}
        if (
            st.get("position") == "relative"
            and _points(st.get("width"))
            and _points(st.get("height"))
        ):
            pages.append(el)
    inside = set(pages)
    return [p for p in pages if not any(a in inside for a in p.iterancestors())]


def _scan(page, number: int, hidden, text_of) -> list:
    """Every text segment and table on a page, with its position from the page's corner."""
    positioned = set()  # elements with a positioned element or a table somewhere below
    for el in page.iter():
        if isinstance(el.tag, str) and el is not page:
            if el.tag == "table" or _style(el).get("position") == "absolute":
                parent = el.getparent()
                while parent is not None and parent is not page and parent not in positioned:
                    positioned.add(parent)
                    parent = parent.getparent()
    found = []

    def loose(el, text, x, y):
        if text and text.strip():
            found.append(Seg(x, y, text.replace(" ", " "), el))

    def visit(el, x, y):
        if not isinstance(el.tag, str) or hidden(el):
            return
        if el.tag == "table":
            found.append(Table(el, number, x, y, " ".join(text_of(el).split())))
            return
        st = _style(el)
        if st.get("position") in ("absolute", "relative"):
            x, y = x + _points(st.get("left")), y + _points(st.get("top"))
            if st["position"] == "absolute" and el not in positioned:
                loose(el, text_of(el), x, y)  # a line, or a piece of one
                return
        loose(el, el.text, x, y)
        for child in el:
            visit(child, x, y)
            loose(el, child.tail, x, y)

    for child in page:
        visit(child, 0.0, 0.0)
    for item in found:
        if isinstance(item, Seg):
            item.size = _points(_inherited(item.el, "font-size")) or 10.0
            weight = _inherited(item.el, "font-weight") or ""
            item.bold = weight in ("bold", "600", "700", "800", "900")
            item.italic = _inherited(item.el, "font-style") == "italic"
            item.underline = "underline" in (_inherited(item.el, "text-decoration") or "")
            item.times = "times" in (_inherited(item.el, "font-family") or "times")
    return found


def _join(a: Seg, b: Seg) -> str:
    """The text of b as it follows a: the whitespace the text already has, a space where the
    layout leaves a gap, and nothing where a word simply continues in another font."""
    if a.text[-1:].isspace() or b.text[:1].isspace():
        return b.text
    if a.times and b.times:
        space = (b.x - a.x - a.width()) / a.size > 0.12
    else:
        space = not (b.text[:1] in ",.;:)%]’”" or a.text[-1:] in "(“[")
    return (" " if space else "") + b.text


def _rows(segs: list) -> list:
    """Segments whose tops are within a fraction of the font size are one row, left to right."""
    rows = []
    for s in sorted(segs, key=lambda s: s.y):
        if rows and abs(s.y - rows[-1][-1].y) <= 0.4 * max(s.size, rows[-1][-1].size):
            rows[-1].append(s)
        else:
            rows.append([s])
    return [sorted(row, key=lambda s: s.x) for row in rows]


def _gutter(rows: list) -> float | None:
    """The x of the gap between two columns of running text, or None for a single column.
    Many rows must break at the same place, with real text on both sides of the break."""
    found = defaultdict(list)
    for row in rows:
        for a, b in zip(row, row[1:], strict=False):
            if (b.x - a.x - a.width()) / a.size >= 2 and len(a.text) >= 25 and len(b.text) >= 25:
                found[round((a.x + a.width() + b.x) / 16)].append((a.x + a.width() + b.x) / 2)
    if not found:
        return None
    mids = max(found.values(), key=len)
    text_rows = sum(len("".join(s.text for s in row)) >= 40 for row in rows)
    return sum(mids) / len(mids) if len(mids) >= 6 and len(mids) >= 0.3 * text_rows else None


def _split(row: list, gutter: float):
    """(column, segments) parts of a row: 0 left, 1 right, -1 for a row across both columns."""
    if any(s.x < gutter - 4 and s.x + s.width() > gutter + 4 for s in row):
        return [(-1, row)]
    left = [s for s in row if s.x + s.width() / 2 < gutter]
    right = [s for s in row if s.x + s.width() / 2 >= gutter]
    if left and right and (right[0].x - left[-1].x - left[-1].width()) / left[-1].size < 1.5:
        return [(-1, row)]
    return [(c, part) for c, part in ((0, left), (1, right)) if part]


def _lines(segs: list, number: int) -> list:
    """Lines in reading order: the page top to bottom, and where it has two columns each band
    between full-width lines is read left column first."""
    rows = _rows(segs)
    gutter = _gutter(rows)
    if gutter is None:
        return [_line(row, number) for row in rows]
    parts = [(c, part) for row in rows for c, part in _split(row, gutter)]
    full = sorted(part[0].y for c, part in parts if c == -1)
    parts.sort(key=lambda t: (sum(y <= t[1][0].y for y in full), t[0], t[1][0].y))
    return [_line(part, number) for _, part in parts]


def _line(segs: list, number: int) -> Line:
    text = segs[0].text
    for a, b in zip(segs, segs[1:], strict=False):
        text += _join(a, b)
    total, bold, italic, underline = 0, 0, 0, 0
    sizes = Counter()
    for s in segs:
        n = len("".join(s.text.split()))
        total += n
        bold += n * s.bold
        italic += n * s.italic
        underline += n * s.underline
        sizes[s.size] += n
    total = total or 1
    return Line(
        segs=segs,
        page=number,
        text=" ".join(text.split()),
        x0=segs[0].x,
        x1=segs[-1].x + segs[-1].width(),
        y=segs[0].y,
        size=sizes.most_common(1)[0][0],
        bold=bold >= 0.9 * total,
        italic=italic >= 0.9 * total,
        underline=underline >= 0.9 * total,
    )


def _margin_key(line, height: float):
    """A key for lines in the top or bottom margin (text and which margin), else None."""
    if line.y < 0.08 * height or line.y > 0.9 * height:
        # Page numbers, in digits or roman numerals, all compare as "#".
        text = re.sub(r"\d+", "#", line.text)
        return ("#" if re.fullmatch(r"[ivxlc]+|#", text, re.I) else text), line.y < height / 2
    return None


def _furniture(lines_by_page: list, heights: list) -> set:
    """Margin lines that repeat on many pages: page numbers, a running header, a link back to
    the contents."""
    seen = defaultdict(set)
    for number, (lines, height) in enumerate(zip(lines_by_page, heights, strict=True)):
        for line in lines:
            key = _margin_key(line, height)
            if key and len(line.text) <= 60:
                seen[key].add(number)
    need = 3
    return {key for key, pages in seen.items() if len(pages) >= need}


def _right_edge(lines: list) -> float | None:
    """Where long lines end, near the right margin. None when there are too few to tell."""
    ends = sorted(line.x1 for line in lines if len(line.text) >= 80)
    return ends[int(0.9 * len(ends))] if len(ends) >= 20 else None


def _starts_paragraph(prev: Line, line: Line, edge, below: bool) -> bool:
    """Whether line opens a paragraph. below: it is further down the same page and column;
    otherwise it follows a page or column break, where there is no vertical gap to go by."""
    if abs(line.size - prev.size) > 0.4 or line.bold != prev.bold:
        return True
    if line.italic != prev.italic or line.underline != prev.underline:
        return True
    if _MARKER.match(line.segs[0].text.strip()) and len(line.segs) > 1:
        return True  # a bullet or "(a)" opens an entry
    if _RULE.match(prev.text) or _RULE.match(line.text):
        return True
    last, first = prev.text[-1:], line.text[:1]
    if below:
        if line.y - prev.y > 1.5 * line.size:
            return True
        # A clearly short line that ends a sentence, or is far short of the margin, ends the
        # paragraph. A long word that did not fit leaves a gap of up to a few ems, not more.
        if edge is None:
            return False
        return (prev.x1 < edge - 60 and last in _TERMINAL) or (
            prev.x1 < edge - 120 and (first.isupper() or first.isdigit())
        )
    if last in _DASHES:
        return False
    if last in _TERMINAL and not first.islower():
        return True
    full = edge is not None and prev.x1 >= edge - 12
    return not (full or last not in _TERMINAL)


def _text(lines: list) -> str:
    out = lines[0].text
    for line in lines[1:]:
        # A word split at the end of a line keeps its hyphen and gets no space.
        glue = out[-1:] in _DASHES and out[-2:-1].strip() and line.text[:1].isalnum()
        out += ("" if glue else " ") + line.text
    return out


def _para(lines: list) -> Para:
    text = _text(lines)
    letters = [c for c in text if c.isalpha()]
    bold = all(line.bold for line in lines)
    italic = all(line.italic for line in lines)
    underline = all(line.underline for line in lines)
    if bold:
        heading = len(lines) <= MAX_HEADING_LINES and len(text) <= MAX_HEADING_CHARS
    else:
        # An italic or underlined line or two without punctuation at the end is a sub-heading.
        heading = (
            (italic or underline)
            and len(lines) <= 2
            and len(text) <= 100
            and text[-1] not in ".,;:?)"
        )
    return Para(
        text=text,
        elements=[s.el for line in lines for s in line.segs],
        page=lines[0].page,
        size=lines[0].size,
        bold=bold,
        italic=italic,
        underline=underline,
        upper=bool(letters) and all(c.isupper() for c in letters),
        lines=len(lines),
        heading=heading,
    )


def layout(pages: list, hidden, text_of) -> list:
    """The document's paragraphs, headings and tables in reading order, as Para and Table."""
    scanned = [_scan(page, n, hidden, text_of) for n, page in enumerate(pages, 1)]
    heights = [_points(_style(page).get("height")) or 792.0 for page in pages]
    lines_by_page = [
        _lines([i for i in items if isinstance(i, Seg)], n) for n, items in enumerate(scanned, 1)
    ]
    furniture = _furniture(
        [
            lines + [i for i in items if isinstance(i, Table)]
            for lines, items in zip(lines_by_page, scanned, strict=True)
        ],
        heights,
    )
    edge = _right_edge([line for lines in lines_by_page for line in lines])

    out, current = [], []

    def close():
        nonlocal current
        if current:
            out.append(_para(current))
            current = []

    for items, lines, height in zip(scanned, lines_by_page, heights, strict=True):
        lines = [l for l in lines if _margin_key(l, height) not in furniture]  # noqa: E741
        tables = sorted(
            (i for i in items if isinstance(i, Table) and _margin_key(i, height) not in furniture),
            key=lambda t: t.y,
        )
        for line in lines:
            while tables and tables[0].y <= line.y:
                close()
                out.append(tables.pop(0))
            if current and _starts_paragraph(
                current[-1], line, edge, current[-1].page == line.page and line.y >= current[-1].y
            ):
                close()
            current.append(line)
        for table in tables:
            close()
            out.append(table)
    close()
    return out

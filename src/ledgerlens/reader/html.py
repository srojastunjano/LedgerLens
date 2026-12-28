"""HTML (and inline XBRL) filings to ordered blocks and the figures tagged in them.

Pure: bytes in, ParsedDocument out. EDGAR HTML rarely uses h1-h6, so headings are found by
pattern (Part, Item) and by being entirely bold.
"""

import re
from collections import Counter

from lxml import etree

from ledgerlens.models import Block, ParsedDocument
from ledgerlens.reader import fixed_layout, ixbrl

BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "body", "center", "dd", "details", "dir", "div",
    "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "html", "li", "main", "nav", "ol", "p", "pre", "section", "table", "ul",
}  # fmt: skip
CELL_TAGS = {"caption", "tbody", "td", "tfoot", "th", "thead", "tr"}
HIDDEN_TAGS = {"head", "script", "style", "title"}
HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

PART_LEVEL, ITEM_LEVEL, NOTE_LEVEL, BOLD_LEVEL = 1, 2, 9, 10  # h1..h6 are levels 3..8

# Real tables have under 1,400 cells, 15 columns and small spans. Beyond these a table is read as
# plain text, because building its grid would take memory and time without bound.
MAX_TABLE_CELLS = 50_000
MAX_TABLE_COLUMNS = 5_000
MAX_TABLE_WORK = 2_000_000  # spans marked and covered cells visited, summed over the rows
_LATIN1 = {"iso-8859-1", "latin1", "latin-1", "ascii", "us-ascii", "iso8859-1", "l1"}
_DISPLAY_INLINE = re.compile(r"display\s*:\s*inline\s*(;|$)", re.I)
_DISPLAY_NONE = re.compile(r"display\s*:\s*none", re.I)
_BOLD = re.compile(r"font-weight\s*:\s*(bold|[6-9]00)", re.I)
_PART = re.compile(r"^part\s+([ivx]+|\d+)\b[\s.:\-\u2013\u2014]*(.*)$", re.I)
_ITEM = re.compile(r"^item\s+(\d+(?:\.\d+)?[a-c]?)\b\.?[\s:\-\u2013\u2014]*(.*)$", re.I)
# "2. Cash and equivalents", "2.Cash" and "Note 2 - Cash and equivalents": a numbered note title.
_NOTE = re.compile(
    r"^(?:(\d{1,2})\.\s*(?=[^\W\d_])|note\s+(\d{1,2})\s*[-\u2013\u2014:.]\s*)\S", re.I
)
# A financial statement's title with its period or units line: "... consolidated balance sheets
# At December 28, 2025 (Dollars in Millions)".
_STATEMENT = re.compile(
    r"^.{0,60}?\bconsolidated\s+(?:balance\s+sheets?|statements?\s+of\s+[a-z ,]+?)\s"
    r".{0,150}?\((?:dollars|in\s+(?:millions|thousands)|amounts)",
    re.I,
)
_PAGE_NUMBER = re.compile(r"(^|\s)\d{1,3}$")
_NUMERAL = re.compile(r"^([IVX]+|\d+(\.\d+)?[A-C]?)\.?$")
_SMALL_WORDS = {"a", "an", "and", "for", "in", "of", "on", "or", "the", "to"}
# A cell that only marks a list entry: a bullet, "(1)", "a.".
_MARKER = re.compile(
    r"^(\(?[A-Za-z0-9]{1,3}[.)]|\([A-Za-z0-9]{1,3}\)|[\u2022\u00b7\u25aa\u25a0\u25cf\u25cb*\u2013\u2014-])$"
)
_NUMERIC = re.compile(r"^[($\u20ac\u00a3-]*[\d.,]+[)%]*$")
_PREFIX_CELL = re.compile(r"^[($\u20ac\u00a3\u00a5]+$")
_SUFFIX_CELL = re.compile(r"^[)%]+$")
_NUMBER_START = re.compile(r"^[(\-\u2013\u2014.\d]")
_NUMBER_END = re.compile(r"[\d)\u2013\u2014%-]$")


def _parse(content: bytes):
    """The document root. XML when well-formed (inline XBRL is), otherwise forgiving HTML.
    Entities are not resolved and nothing is fetched."""
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
        return etree.fromstring(content, parser), False
    except etree.XMLSyntaxError:
        pass
    # EDGAR .txt-style exhibits carry SGML tags before <html>.
    m = re.search(rb"<html", content, re.I)
    text = _decode(content[m.start() :] if m else content)
    parser = etree.HTMLParser(no_network=True, huge_tree=True, encoding="utf-8")
    root = etree.fromstring(text.encode("utf-8"), parser)
    if root is None:
        raise ValueError("empty document")
    return root, True


def _decode(content: bytes) -> str:
    """HTML text from bytes: the declared charset, else UTF-8 if the bytes are valid UTF-8, else
    windows-1252. Latin-1 and ASCII declarations mean windows-1252, as in browsers."""
    if content.startswith(b"\xef\xbb\xbf"):
        return content[3:].decode("utf-8", errors="replace")
    declared = re.search(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w.:-]+)", content[:4096], re.I)
    candidates = []
    if declared:
        name = declared.group(1).decode("ascii", "replace").lower()
        candidates.append("cp1252" if name in _LATIN1 else name)
    for encoding in (*candidates, "utf-8"):
        try:
            return content.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            pass
    return content.decode("cp1252", errors="replace")


def locate(root, anchor: str):
    """The element an anchor points at in a parsed document."""
    if anchor.startswith("#"):
        found = root.xpath("//*[@id=$id]", id=anchor[1:])
    else:
        found = root.getroottree().xpath(anchor)
    if len(found) != 1:
        raise LookupError(f"anchor {anchor!r} matches {len(found)} elements")
    return found[0]


def resolve_anchor(content: bytes, anchor: str):
    """The element in the original file that a block's anchor points at."""
    return locate(_parse(content)[0], anchor)


def _norm(parts) -> str:
    return " ".join("".join(parts).split())


def _is_bold(el) -> bool:
    style = el.get("style")
    return ixbrl.local(el) in ("b", "strong") or bool(style and _BOLD.search(style))


def _hidden(el) -> bool:
    style = el.get("style")
    return (
        ixbrl.local(el) in HIDDEN_TAGS
        or ixbrl.ix_name(el) == "header"
        or bool(style and _DISPLAY_NONE.search(style))
    )


def _starts_new_line(el, name) -> bool:
    """Block-level elements and table parts break the text. display:inline ones do not."""
    if name not in BLOCK_TAGS and name not in CELL_TAGS:
        return False
    style = el.get("style")
    return not (style and _DISPLAY_INLINE.search(style))


class _Run:
    """Visible text gathered from inline content, with what the heading rules need to know."""

    def __init__(self):
        self.parts = []
        self.chars = 0  # non-space characters
        self.bold = 0  # of which in bold
        self.link = False  # holds a link inside the document
        self.facts = []  # ix:nonFraction elements, in document order
        self.first = None  # first element, to anchor mixed content

    def add(self, text, bold):
        if text:
            self.parts.append(text)
            n = len("".join(text.split()))
            self.chars += n
            if bold:
                self.bold += n

    def merge(self, other):
        self.parts.append(" ")
        self.parts += other.parts
        self.chars += other.chars
        self.bold += other.bold
        self.link = self.link or other.link
        self.facts += other.facts


def _collect(el, run: _Run, bold: bool):
    if _hidden(el):
        return
    name = ixbrl.local(el)
    if name == "br":
        run.add(" ", False)
        return
    bold = bold or _is_bold(el)
    if ixbrl.ix_name(el) == "nonFraction":
        run.facts.append(el)
    elif name == "a" and (el.get("href") or "").startswith("#"):
        run.link = True
    separate = _starts_new_line(el, name)
    if separate:
        run.add(
            " ", False
        )  # <div>a</div><div>b</div> reads "a b", <span>a</span><span>b</span> "ab"
    run.add(el.text, bold)
    for child in el:
        if isinstance(child.tag, str):
            _collect(child, run, bold)
        run.add(child.tail, bold)
    if separate:
        run.add(" ", False)


def _section_title(text: str) -> str:
    """Heading text for a section path. ALL CAPS becomes Title Case."""
    if not text.isupper():
        return text
    words = text.split()
    return " ".join(
        w
        if _NUMERAL.match(w) or any(c.isdigit() for c in w)
        else (w.lower() if i and w.lower() in _SMALL_WORDS else w.capitalize())
        for i, w in enumerate(words)
    )


def _heading_level(text: str, run: _Run) -> int | None:
    """Level of a heading found by pattern or style, None for ordinary text."""
    if run.link or run.facts:
        return None  # contents-page entries are links; real headings are not
    bold = run.chars > 0 and run.bold == run.chars
    for pattern, level in ((_PART, PART_LEVEL), (_ITEM, ITEM_LEVEL)):
        m = pattern.match(text)
        if m:
            if _PAGE_NUMBER.search(m.group(2)):
                return None  # contents-page entry ending in a page number
            return level if len(text) <= 200 and (bold or len(text) <= 120) else None
    if len(text) <= 250 and _STATEMENT.match(text):
        return BOLD_LEVEL
    if bold and len(text) <= 120 and text[0].isupper() and text[-1] not in ".:;,":
        return BOLD_LEVEL
    return None


class _Reader:
    def __init__(self, root, main=None):
        self.root = root
        self.resources = ixbrl.Resources(*(r for r in (main, root) if r is not None))
        self.ids = Counter(root.xpath("//@id"))
        self.blocks = []
        self.figures = []
        self.issues = []
        self.claimed = set()  # facts that have a block
        self.paths = {}
        self.page = None  # page number of the blocks being added, in fixed-layout documents
        self.fixed_pages = fixed_layout.find_pages(root)
        self.fixed_set = set(self.fixed_pages)
        self.fixed_done = False
        self.last_note = 0  # number of the last numbered note title in this part of the document
        self.stack = []  # (level, title) of the headings above the current position
        self.containers = set()  # elements with a block-level element somewhere below
        for el in root.iter():
            if ixbrl.local(el) in BLOCK_TAGS:
                parent = el.getparent()
                while parent is not None and parent not in self.containers:
                    self.containers.add(parent)
                    parent = parent.getparent()

    # --- anchors

    def path(self, el) -> str:
        """The absolute XPath of an element: /*[1]/*[3]/... Finding the numbers of all children of
        a parent in one pass keeps this linear however many siblings there are."""
        if el not in self.paths:
            chain = [el]  # the ancestors that still need a path, nearest first
            while chain[-1].getparent() is not None and chain[-1].getparent() not in self.paths:
                chain.append(chain[-1].getparent())
            top = chain[-1].getparent()
            if top is None:
                self.paths[chain.pop()] = "/*[1]"
            for node in reversed(chain):
                parent = node.getparent()
                base = self.paths[parent]
                n = 0
                for child in parent:
                    if isinstance(child.tag, str):
                        n += 1
                        self.paths[child] = f"{base}/*[{n}]"
        return self.paths[el]

    def anchor(self, el) -> str:
        id_ = el.get("id")
        return f"#{id_}" if id_ and self.ids[id_] == 1 else self.path(el)

    # --- output

    @property
    def section(self) -> str | None:
        return " > ".join(title for _, title in self.stack) or None

    def add(self, kind, text, anchor, *, table_data=None, parent_seq=None, section=...):
        seq = len(self.blocks)
        self.blocks.append(
            Block(
                seq=seq,
                kind=kind,
                section=self.section if section is ... else section,
                page=self.page,
                anchor=anchor,
                text=text,
                table_data=table_data,
                parent_seq=parent_seq,
            )
        )
        return seq

    def add_facts(self, facts, parent_seq, section=...):
        for el in facts:
            self.claimed.add(el)
            anchor = self.anchor(el)
            seq = len(self.blocks)
            try:
                fig = ixbrl.figure(el, seq, self.resources)
            except ixbrl.FactError as e:
                self.issues.append(f"{anchor[:100]}: {e}")
                continue
            if fig is None:  # nil
                continue
            self.add("fact", _norm(el.itertext()), anchor, parent_seq=parent_seq, section=section)
            self.figures.append(fig)

    def note_number(self, text: str, run: _Run) -> int | None:
        """The number of a note title that follows the previous one, else None. Bold "2. Cash" and
        "Note 2 - Cash" count. Older filings do not make them bold, so a title without a space
        after the number ("2.Cash") or written "Note 2 -" also counts, in the financial
        statements only. Notes run 1, 2, 3 in order, which keeps bold numbered list items and
        captions from becoming notes. Only "Note" titles may skip a number, because a title in
        between may not have been found."""
        m = _NOTE.match(text)
        if not m or run.link or run.facts or run.chars == 0:
            return None
        bold = run.bold == run.chars
        number = int(m.group(1) or m.group(2))
        joined = m.group(1) and not text[m.end(1) + 1 : m.end(1) + 2].isspace()
        if not bold and not (
            (m.group(2) or joined) and "financial statements" in (self.section or "").lower()
        ):
            return None
        if len(text) > 160 or text[-1] in ".:;,":
            return None
        step = number - self.last_note
        return number if (step == 1 or (m.group(2) and 0 < step <= 3)) else None

    def add_text(self, run: _Run, anchor: str, level: int | None = None):
        """A heading or paragraph, then its facts."""
        text = _norm(run.parts)
        if not text:
            return
        level = level or _heading_level(text, run)
        if level is None or level >= BOLD_LEVEL:
            number = self.note_number(text, run)
            if number:
                level, self.last_note = NOTE_LEVEL, number
        elif level <= ITEM_LEVEL:
            self.last_note = 0  # a new Part or Item starts the notes again
        if level:
            while self.stack and self.stack[-1][0] >= level:
                self.stack.pop()
            self.stack.append((level, _section_title(text) if level <= ITEM_LEVEL else text))
        seq = self.add("heading" if level else "paragraph", text, anchor)
        self.add_facts(run.facts, seq)

    # --- walking

    def walk(self, el, bold: bool):
        """Blocks for el's content: block children are walked, runs of inline content between
        them become paragraphs."""
        bold = bold or _is_bold(el)
        mixed = el in self.containers
        run = _Run()
        run.add(el.text, bold)

        after_br = False  # one <br> is a line break inside a paragraph, two end the paragraph

        def flush():
            anchor_el = run.first if (mixed and run.first is not None) else el
            self.add_text(run, self.anchor(anchor_el))
            run.__init__()

        for child in el:
            name = ixbrl.local(child)
            if name is None or _hidden(child):
                pass
            elif child in self.fixed_set:
                flush()
                if not self.fixed_done:
                    self.fixed()  # all pages at once: paragraphs run across them
            elif name == "table":
                flush()
                self.table(child, bold)
            elif name == "br":
                if after_br:
                    flush()
                    mixed = True
                else:
                    run.add(" ", False)
                after_br = True
            elif name in HEADING_TAGS:
                flush()
                h = _Run()
                _collect(child, h, bold)
                self.add_text(h, self.anchor(child), level=int(name[1]) + 2)
            elif (name in BLOCK_TAGS and _starts_new_line(child, name)) or child in self.containers:
                flush()
                self.walk(child, bold)
            else:
                if run.first is None:
                    run.first = child
                _collect(child, run, bold)
            run.add(child.tail, bold)
            if name != "br" or (child.tail or "").strip():
                after_br = False
        flush()

    def fixed(self):
        """Blocks for a fixed-layout document, whose pages hold one positioned element per
        printed line. A block built from several lines is anchored at its first line."""
        self.fixed_done = True

        def text_of(el):
            run = _Run()
            _collect(el, run, False)
            return "".join(run.parts)

        items = fixed_layout.layout(self.fixed_pages, _hidden, text_of)

        # Heading styles rank by size, then bold above italic above underline, upright above
        # italic, capitals above lower case. A style used for fewer than three headings, such as
        # the cover page's, ranks lowest so that it never holds the sections that follow.
        def style(p):
            return (-p.size, not p.bold, p.italic, not p.underline, not p.upper)

        counts = Counter(style(p) for p in items if getattr(p, "heading", False))
        common = sorted(k for k, n in counts.items() if n >= 3)
        for item in items:
            self.page = item.page
            if isinstance(item, fixed_layout.Table):
                self.table(item.element, False)
                continue
            run = _Run()
            run.add(item.text, item.bold)
            for el in item.elements:
                part = _Run()
                _collect(el, part, False)
                run.link = run.link or part.link
                run.facts += part.facts
            level = _heading_level(item.text, run)
            if level not in (PART_LEVEL, ITEM_LEVEL):
                level = None
                if item.heading:
                    k = style(item)
                    level = BOLD_LEVEL + (common.index(k) if k in common else len(common))
            self.add_text(run, self.anchor(item.elements[0]), level)
        self.page = None

    def table(self, table, bold: bool):
        """Blocks for a table. Cells are placed as in the HTML table model: a cell with a
        rowspan or colspan occupies those columns in the rows it covers, and the cells of the
        rows below it are pushed past them."""
        trs = [
            tr for tr in table.iter() if ixbrl.local(tr) == "tr" and self.nearest_table(tr) is table
        ]
        cells_in_table = sum(len(tr) for tr in trs)
        if cells_in_table > MAX_TABLE_CELLS:
            return self.table_as_text(table, bold, f"{cells_in_table} cells")

        # A rowspan stops at the end of its row group (thead, tbody, tfoot), and rowspan="0"
        # runs to that end. left[i] counts the rows from trs[i] to the end of its group.
        left, count = [0] * len(trs), Counter()
        for i in reversed(range(len(trs))):
            count[trs[i].getparent()] += 1
            left[i] = count[trs[i].getparent()]

        rows = []  # (tr, [(td, run)], {first column of a cell: text}, {first column: width})
        repeated = []  # per row, {column: label} for labels spanning down from rows above
        busy, group = {}, None  # column -> [rows still covered, repeatable label or None]
        work = 0
        for i, tr in enumerate(trs):
            if tr.getparent() is not group:
                busy, group = {}, tr.getparent()
            cells, texts, wide, col, below, labels = [], {}, {}, 0, {}, {}
            for td in tr:
                if ixbrl.local(td) not in ("td", "th"):
                    continue
                while col in busy:
                    col += 1
                run = _Run()
                _collect(td, run, bold)
                text = texts[col] = _norm(run.parts)
                cells.append((td, run))
                span = td.get("colspan", "1")
                n = int(span) if span.isdigit() and 0 < int(span) <= 1000 else 1
                if n > 1:
                    wide[col] = n
                down = _rowspan(td.get("rowspan"), left[i])
                work += n
                if down > 1:
                    # Only a label (words, no figures) is repeated, in the rows below it that
                    # hold figures: "J. Duato" over his three years, never a value.
                    label = text if _is_label(text, run, td) else None
                    for c in range(col, col + n):
                        below[c] = [down - 1, label if c == col else None]
                col += n
            work += len(busy) + 1
            if col > MAX_TABLE_COLUMNS or work > MAX_TABLE_WORK:
                return self.table_as_text(table, bold, f"{col} columns, {len(trs)} rows")
            for c, (rows_left, label) in busy.items():
                if label:
                    labels[c] = label
                if rows_left > 1:
                    below[c] = [rows_left - 1, label]
            busy = below
            rows.append((tr, cells, texts, wide))
            repeated.append(labels)
        kept = [i for i, row in enumerate(rows) if any(row[2].values())]
        filled = [rows[i] for i in kept]
        repeated = [repeated[i] for i in kept]

        one_cell = [td for _, cells, _, _ in filled for td, run in cells if run.chars]
        if len(one_cell) == 1 and one_cell[0] in self.containers:
            return self.walk(one_cell[0], bold)  # a table that only lays out the page

        if self.is_layout([[t for t in texts.values() if t] for _, _, texts, _ in filled]):
            for tr, cells, _, _ in filled:
                run = _Run()
                for _, cell_run in cells:
                    if cell_run.chars:
                        run.merge(cell_run)
                self.add_text(run, self.anchor(tr))
            return

        spans = {(r, c): n for r, (*_, wide) in enumerate(filled) for c, n in wide.items()}
        grid = [{c: t for c, t in texts.items() if t} for _, _, texts, _ in filled]
        for row in grid:
            _join_split_numbers(row)
        _align_spanning(grid, spans)
        for row, labels in zip(grid, repeated, strict=True):
            if any(re.search(r"\d", t) for t in row.values()):  # not into header rows
                for c, label in labels.items():
                    row.setdefault(c, label)
        keep = sorted({c for row in grid for c, t in row.items() if t})
        grid = [[row.get(c, "") for c in keep] for row in grid]
        text = "\n".join(" | ".join(row).rstrip(" |") for row in grid)
        facts = [f for _, cells, _, _ in filled for _, run in cells for f in run.facts]
        seq = self.add("table", text, self.anchor(table), table_data={"rows": grid})
        self.add_facts(facts, seq)

    def table_as_text(self, table, bold: bool, size: str):
        """A table too large for a grid: its text in reading order, and an issue."""
        run = _Run()
        _collect(table, run, bold)
        self.issues.append(
            f"{self.anchor(table)[:100]}: table too large to read as rows and columns ({size}); "
            "its text is kept in reading order"
        )
        self.add_text(run, self.anchor(table))

    def nearest_table(self, el):
        el = el.getparent()
        while el is not None and ixbrl.local(el) != "table":
            el = el.getparent()
        return el

    @staticmethod
    def is_layout(rows) -> bool:
        """Bullets, headings and page footers are laid out with tables. Data tables are not."""
        if len(rows) <= 1:
            # A single row is layout, unless it reads like a row of figures.
            return not rows or len(rows[0]) < 3 or sum(bool(_NUMERIC.match(c)) for c in rows[0]) < 2
        return all(len(r) == 2 and _MARKER.match(r[0]) for r in rows)

    def finish(self):
        """Facts no visible block holds (ix:hidden, display:none) get a block of their own."""
        hidden = [
            el for el in self.root.iter() if ixbrl.ix_name(el) == "nonFraction"
            and el not in self.claimed
        ]  # fmt: skip
        self.add_facts(hidden, None, section=None)


def _rowspan(value, rows: int) -> int:
    """How many rows a cell covers: 1 when missing or invalid, all `rows` to the end of its row
    group for "0", and never more than `rows`."""
    if value is None or not value.strip().isdigit():
        return 1
    n = int(value)
    return rows if n == 0 else max(1, min(n, rows))


def _is_label(text: str, run: _Run, td) -> bool:
    """A cell that names its rows (a person, a segment) rather than reporting a value."""
    return (
        bool(re.search("[^\\W\\d_]", text))
        and not re.search(r"\d", text)
        and not run.facts
        and ixbrl.local(td) != "th"
        and not any(ixbrl.local(a) == "thead" for a in td.iterancestors())
    )


def _join_split_numbers(row: dict[int, str]):
    """Put "$" and "(" in front of the next number, ")" and "%" after the previous one."""
    for c in sorted(row):
        text = row[c]
        if text and _PREFIX_CELL.match(text):
            target = next((t for t in sorted(row) if t > c and row[t]), None)
            if target is not None and _NUMBER_START.match(row[target]):
                row[target] = text + row[target]
                row[c] = ""
        elif text and _SUFFIX_CELL.match(text):
            target = next((t for t in sorted(row, reverse=True) if t < c and row[t]), None)
            if target is not None and _NUMBER_END.search(row[target]):
                row[target] += text
                row[c] = ""


def _align_spanning(grid: list[dict[int, str]], spans: dict):
    """A heading over several columns sits in its first column. Move it to the first column of
    its span that holds figures, so dropping the empty columns leaves it above them."""
    used = {c for r, row in enumerate(grid) for c, t in row.items() if t and (r, c) not in spans}
    for (r, c), n in spans.items():
        if grid[r].get(c) and c not in used:
            for t in range(c + 1, c + n):
                if t in used and not grid[r].get(t):
                    grid[r][t], grid[r][c] = grid[r][c], ""
                    break


def read_html(content: bytes, main: bytes | None = None) -> ParsedDocument:
    """`main` is the filing's main document, for an exhibit whose tagged facts use its contexts
    and units."""
    root, html_only = _parse(content)
    reader = _Reader(root, None if main is None else _parse(main)[0])
    try:
        reader.walk(root, False)
    except RecursionError:
        raise ValueError("document is nested too deeply to read") from None
    reader.finish()
    if html_only and re.search(rb"<ix:nonfraction", content, re.I):
        reader.issues.append(f"{reader.path(root)}: not well-formed XML, inline XBRL facts ignored")
    return ParsedDocument(blocks=reader.blocks, figures=reader.figures, issues=reader.issues)

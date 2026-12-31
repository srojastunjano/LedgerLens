"""What changed in the text between two filings: paragraphs and headings added, removed or
reworded. Compares words only; it does not judge whether a change matters."""

import re
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher

SIMILAR = 0.5  # share of words in common, in order, from which two paragraphs are one, reworded
MIN_WORDS = 8  # shorter text must be equal: it could occur inside another paragraph by chance
PAGE_LINES = 5  # a short line repeated this often, except for a rising number, is a page footer
CONTEXT = 5  # unchanged words shown on each side of an edit
_PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "​": ""})
_MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
)


@dataclass
class Unit:
    """A paragraph or heading: one block, or several when a page break split it."""

    ids: list[int]
    kind: str
    section: str | None
    words: list[str]  # as in the filing
    order: int
    key: list[str] = field(init=False)  # the words with plain quotes and dashes, to compare

    def __post_init__(self) -> None:
        self.key = [w.translate(_PLAIN) for w in self.words]
        self.text = " ".join(self.key)


@dataclass
class Text:
    """What is compared of a document, and its tables, which are only searched: a paragraph
    that another year stands in a table is not new."""

    units: list[Unit]
    tables: list[str]


@dataclass
class Change:
    change: str  # added, removed, reworded, numbers_only
    new: Unit | None
    old: Unit | None
    similarity: float | None = None

    def edits(self) -> list[tuple[str, str]]:
        """The changed words, before and after, with some unchanged words around them."""
        matcher = SequenceMatcher(None, self.old.key, self.new.key, autojunk=False)
        return [
            (
                " ".join(self.old.words[group[0][1] : group[-1][2]]),
                " ".join(self.new.words[group[0][3] : group[-1][4]]),
            )
            for group in matcher.get_grouped_opcodes(CONTEXT)
        ]


def read(blocks: list[tuple[int, str, str | None, str]]) -> Text:
    """The paragraphs, headings and tables of a document, from its (id, kind, section, text)
    blocks in order. Page footers and numbers are left out, and a paragraph they split is joined."""
    rows = [(i, kind, section, text.split()) for i, kind, section, text in blocks]
    footers = _page_lines([(i, " ".join(w)) for i, kind, _, w in rows if kind == "paragraph"])
    result: list[Unit] = []
    page_break = False
    for i, kind, section, words in rows:
        if i in footers:
            page_break = True
            continue
        if kind not in ("paragraph", "heading") or not words:
            result.append(Unit([i], "other", section, [], len(result)))  # a boundary
            page_break = False
            continue
        last = result[-1] if result else None
        if (
            last
            and kind == last.kind == "paragraph"
            and len(last.words) >= MIN_WORDS
            and not re.search(r"[.!?:;][\"')\]”’]*$", last.words[-1])
            and (page_break or words[0][0].islower())
        ):
            result[-1] = Unit([*last.ids, i], kind, last.section, last.words + words, last.order)
        else:
            result.append(Unit([i], kind, section, words, len(result)))
        page_break = False
    tables = [text for _, kind, _, text in blocks if kind == "table"]
    return Text([u for u in result if u.kind != "other"], tables)


def _page_lines(paragraphs: list[tuple[int, str]]) -> set[int]:
    lines: dict[str, list[tuple[int, int]]] = {}
    for i, text in paragraphs:
        numbers = re.findall(r"\d+", text)
        if numbers and len(numbers[-1]) < 5 and len(text.split()) <= MIN_WORDS:
            lines.setdefault(re.sub(r"\d+", "#", text), []).append((i, int(numbers[-1])))
    return {
        i
        for found in lines.values()
        if len(found) >= PAGE_LINES
        and all(a < b for (_, a), (_, b) in zip(found, found[1:], strict=False))
        for i, _ in found
    }


def compare(old: Text, new: Text) -> tuple[list[Change], list[Unit]]:
    """The changes from old to new, and the units of new that did not change. Text that only
    moved, or whose paragraph was split or joined, is not a change."""
    added, cut_new, same = _not_in(new, old)
    removed, cut_old, _ = _not_in(old, new)
    # Unchanged text that is only a part of a changed paragraph on the other side.
    parts_new = {id(o): [n for n in cut_new if _inside(n, o)] for o in removed}
    parts_old = {id(n): [o for o in cut_old if _inside(o, n)] for n in added}

    changes, used = [], set()
    for _, _, n, o in sorted(
        _pairs(added, removed, parts_old, parts_new), key=lambda p: (-p[0], p[1])
    ):
        if id(n) in used or id(o) in used:
            continue
        used |= {id(n), id(o)}
        changes.append(_reworded(_join([n, *parts_new[id(o)]]), _join([o, *parts_old[id(n)]])))
    for n in added:
        if id(n) not in used:
            parts = parts_old[id(n)]
            changes.append(_reworded(n, _join(parts)) if parts else Change("added", n, None))
    for o in removed:
        if id(o) not in used:
            parts = parts_new[id(o)]
            changes.append(_reworded(_join(parts), o) if parts else Change("removed", None, o))

    # The same words, only cut or joined in another way.
    equal = [c for c in changes if c.old and c.new and _squash(c.old.text) == _squash(c.new.text)]
    changes = [c for c in changes if c not in equal]
    inside_a_change = {i for c in changes if c.new for i in c.new.ids}
    unchanged = [u for u in same + cut_new if u.ids[0] not in inside_a_change]
    unchanged += [c.new for c in equal]
    rank = {"added": 0, "removed": 1, "reworded": 2, "numbers_only": 3}
    changes.sort(
        key=lambda c: (
            rank[c.change],
            c.similarity if c.change == "reworded" else 0,
            (c.new or c.old).order,
        )
    )
    return changes, unchanged


def _not_in(text: Text, other: Text) -> tuple[list[Unit], list[Unit], list[Unit]]:
    """Split the units into: those the other document does not have, those it has with other
    paragraph limits, spaces or in a table, and those it has as they are."""
    whole = {u.text for u in other.units}
    running = "\n".join(map(_squash, [" ".join(u.text for u in other.units), *other.tables]))
    missing, cut, same = [], [], []
    for u in text.units:
        if u.text in whole:
            same.append(u)
        elif len(u.key) >= MIN_WORDS and _squash(u.text) in running:
            cut.append(u)
        else:
            missing.append(u)
    return missing, cut, same


def _squash(text: str) -> str:
    """The text without spaces and cell borders, which vary with the layout."""
    return re.sub(r"[\s|]+", "", text.translate(_PLAIN))


def _inside(part: Unit, unit: Unit) -> bool:
    return f" {part.text} " in f" {unit.text} "


def _without(unit: Unit, parts: list[Unit]) -> list[str]:
    text = f" {unit.text} "
    for part in parts:
        text = text.replace(f" {part.text} ", " ", 1)
    return text.split()


def _pairs(added, removed, parts_old, parts_new):
    """(similarity, distance, new, old) of the paragraphs similar enough to be the same one."""
    olds = [(o, words, Counter(words)) for o in removed
            for words in [_without(o, parts_new[id(o)])]]  # fmt: skip
    for n in added:
        words = _without(n, parts_old[id(n)])
        count = Counter(words)
        for o, old_words, old_count in olds:
            total = len(words) + len(old_words)
            smaller = min(len(words), len(old_words))
            # The words in common, in any order, are at least those in common in order.
            if not smaller or 2 * smaller < SIMILAR * total:
                continue
            if 2 * (count & old_count).total() < SIMILAR * total:
                continue
            ratio = SequenceMatcher(None, old_words, words, autojunk=False).ratio()
            if ratio >= SIMILAR:
                yield ratio, abs(n.order - o.order), n, o


def _join(units: list[Unit]) -> Unit:
    units = sorted(units, key=lambda u: u.order)
    if len(units) == 1:
        return units[0]
    first = units[0]
    ids = [i for u in units for i in u.ids]
    return Unit(ids, first.kind, first.section, [w for u in units for w in u.words], first.order)


def _reworded(new: Unit, old: Unit) -> Change:
    ratio = SequenceMatcher(None, old.key, new.key, autojunk=False).ratio()
    kind = "numbers_only" if _mask(new.text) == _mask(old.text) else "reworded"
    return Change(kind, new, old, ratio)


def _mask(text: str) -> str:
    """The text without its numbers and month names."""
    return re.sub(rf"\d+(?:[.,]\d+)*|\b(?:{_MONTHS})\b", "#", text)

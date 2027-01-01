"""What changed in the text between two filings: paragraphs and headings added, removed or
reworded. Compares words only; it does not judge whether a change matters."""

import heapq
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import cached_property

SIMILAR = 0.5  # share of words in common, in order, from which two paragraphs are one, reworded
MIN_WORDS = 8  # shorter text must be equal: it could occur inside another paragraph by chance
PAGE_LINES = 5  # a short line repeated this often, with a rising number, is a page footer
PAGE_GAP = 5  # most a page number rises from one footer to the next; a year is not one
CONTEXT = 5  # unchanged words shown on each side of an edit
BUDGET = 10  # seconds of the thread's own CPU time for one comparison, edits included
MAX_WORDS = 3000  # longest text compared word by word (0.5 s at worst); the longest real: 1,220
MAX_PAIRS = 100_000  # similar pairs kept, the best ones: 2,000 alike paragraphs make 4 million
_PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "​": ""})
_MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
)


class TooLong(Exception):
    """The comparison needs more time than the budget, or a text that is too long to compare."""


class Budget:
    """The CPU time left for one comparison. The thread's own time, so that waiting is free and
    a call that is given up on stops by itself."""

    def __init__(self, seconds: float = BUDGET):
        self.end = time.thread_time() + seconds

    def check(self) -> None:
        if time.thread_time() > self.end:
            raise TooLong


def plain(text: str) -> str:
    """The text with plain quotes and dashes."""
    return text.translate(_PLAIN)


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
        self.key = [plain(w) for w in self.words]
        self.text = " ".join(self.key)
        self.squashed = _squash(self.text)

    @cached_property
    def starts(self) -> set[int]:
        """Where the words start in `squashed`."""
        at, found = 0, set()
        for word in self.key:
            found.add(at)
            at += len(_squash(word))
        return found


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
    partly: bool = False  # added or removed, but a whole sentence of it stands in the other report

    def edits(self, budget: Budget) -> list[tuple[str, str]]:
        """The changed words, before and after, with some unchanged words around them."""
        matcher = _matcher(self.old.key, self.new.key, budget)
        return [
            (
                " ".join(self.old.words[group[0][1] : group[-1][2]]),
                " ".join(self.new.words[group[0][3] : group[-1][4]]),
            )
            for group in matcher.get_grouped_opcodes(CONTEXT)
        ]


def read(blocks: list[tuple[int, str, str | None, str]], budget: Budget | None = None) -> Text:
    """The paragraphs, headings and tables of a document, from its (id, kind, section, text)
    blocks in order. Page footers and numbers are left out, and a paragraph they split is joined.
    Raises TooLong when the budget runs out."""
    budget = budget or Budget()
    rows = [(i, kind, section, text.split()) for i, kind, section, text in blocks]
    footers = _page_lines(
        [(i, " ".join(w)) for i, kind, _, w in rows if kind == "paragraph"], budget
    )
    parts: list[list] = []  # [ids, kind, section, words] of each unit, a boundary being "other"
    page_break = False
    for i, kind, section, words in rows:
        budget.check()
        if i in footers:
            page_break = True
            continue
        if kind not in ("paragraph", "heading") or not words:
            parts.append([[i], "other", section, []])
            page_break = False
            continue
        last = parts[-1] if parts else None
        if (
            last
            and kind == last[1] == "paragraph"
            and len(last[3]) >= MIN_WORDS
            and not re.search(r"[.!?:;][\"')\]”’]*$", last[3][-1])
            and (page_break or words[0][0].islower())
        ):
            last[0].append(i)
            last[3].extend(words)
        else:
            parts.append([[i], kind, section, words])
        page_break = False
    tables = [text for _, kind, _, text in blocks if kind == "table"]
    units = [Unit(*part, order) for order, part in enumerate(parts) if part[1] != "other"]
    return Text(units, tables)


def _page_lines(paragraphs: list[tuple[int, str]], budget: Budget) -> set[int]:
    """The short lines of a page footer: in each group of lines that differ only in their last
    number, the longest run of numbers that rise page by page, if it has PAGE_LINES lines. A
    number out of the run (a year, a figure) is text; the same number twice is one page."""
    lines: dict[str, list[tuple[int, int]]] = {}
    for i, text in paragraphs:
        budget.check()
        numbers = re.findall(r"\d+", text)
        if numbers and len(numbers[-1]) < 5 and len(text.split()) <= MIN_WORDS:
            lines.setdefault(re.sub(r"\d+", "#", text), []).append((i, int(numbers[-1])))
    pages: set[int] = set()
    for found in lines.values():
        if len(found) < PAGE_LINES:
            continue
        best: list[list[int]] = []  # best[j]: the longest run ending at line j, as indexes
        for j, (_, number) in enumerate(found):
            budget.check()
            runs = [run for run in best if 0 < number - found[run[-1]][1] <= PAGE_GAP]
            best.append([*max(runs, key=len, default=[]), j])
        run = set(max(best, key=len))
        if len(run) >= PAGE_LINES:
            pages |= {
                found[j][0]
                for j in range(len(found))
                if j in run
                or (j - 1 in run and found[j - 1][1] == found[j][1])
                or (j + 1 in run and found[j + 1][1] == found[j][1])
            }
    return pages


def compare(
    old: Text, new: Text, budget: Budget | None = None
) -> tuple[list[Change], list[Unit]]:
    """The changes from old to new, and the units of new that did not change. Text that only
    moved, or whose paragraph was split or joined, is not a change. Raises TooLong when the
    budget runs out or a text is too long to compare."""
    budget = budget or Budget()
    run_old, run_new = Running(old), Running(new)
    added, cut_new, same = _not_in(new, old, run_old, budget)
    removed, cut_old, _ = _not_in(old, new, run_new, budget)
    # Unchanged text that is only a part of a changed paragraph on the other side.
    parts_new = _parts(removed, cut_new, budget)
    parts_old = _parts(added, cut_old, budget)

    changes, used = [], set()
    for _, _, n, o in sorted(
        _pairs(added, removed, parts_old, parts_new, budget), key=lambda p: (-p[0], p[1])
    ):
        if id(n) in used or id(o) in used:
            continue
        used |= {id(n), id(o)}
        changes.append(
            _reworded(_join([n, *parts_new[id(o)]]), _join([o, *parts_old[id(n)]]), budget)
        )
    for n in added:
        if id(n) not in used:
            parts = parts_old[id(n)]
            changes.append(
                _reworded(n, _join(parts), budget) if parts else Change("added", n, None)
            )
    for o in removed:
        if id(o) not in used:
            parts = parts_new[id(o)]
            changes.append(
                _reworded(_join(parts), o, budget) if parts else Change("removed", None, o)
            )
    for c in changes:
        if c.change in ("added", "removed"):
            c.partly = _has_sentence(c.new or c.old, run_old if c.new else run_new, budget)

    # The same words, only cut or joined in another way.
    equal = [c for c in changes if c.old and c.new and _squash(c.old.text) == _squash(c.new.text)]
    same_words = {id(c) for c in equal}
    changes = [c for c in changes if id(c) not in same_words]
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


class Running:
    """All the text of a document, paragraphs and tables, without spaces, and where its words
    start."""

    def __init__(self, text: Text):
        self.text = "\n".join(map(_squash, [" ".join(u.text for u in text.units), *text.tables]))
        self.starts: set[int] = set()
        at = 0
        for words in [[w for u in text.units for w in u.key], *(t.split() for t in text.tables)]:
            for word in words:
                self.starts.add(at)
                at += len(_squash(word))
            at += 1  # the line break between the paragraphs and each table

    def has(self, squashed: str, budget: Budget) -> bool:
        """The text stands in it, starting at a word or after a sign, never inside a word or a
        number ("12" is not in "112")."""
        return _find(self.text, self.starts, squashed, budget)


def _find(text: str, starts: set[int], part: str, budget: Budget) -> bool:
    at = text.find(part)
    while at >= 0:
        budget.check()
        if at in starts or (at > 0 and not text[at - 1].isalnum()):
            return True
        at = text.find(part, at + 1)
    return False


def _not_in(
    text: Text, other: Text, running: Running, budget: Budget
) -> tuple[list[Unit], list[Unit], list[Unit]]:
    """Split the units into: those the other document does not have, those it has with other
    paragraph limits, spaces or in a table, and those it has as they are."""
    whole = {u.text for u in other.units}
    missing, cut, same = [], [], []
    for u in text.units:
        budget.check()
        if u.text in whole:
            same.append(u)
        elif len(u.key) >= MIN_WORDS and running.has(u.squashed, budget):
            cut.append(u)
        else:
            missing.append(u)
    return missing, cut, same


def _squash(text: str) -> str:
    """The text without spaces and cell borders, which vary with the layout."""
    return re.sub(r"[\s|]+", "", plain(text))


def _parts(units: list[Unit], cut: list[Unit], budget: Budget) -> dict[int, list[Unit]]:
    """For each unit, the cut units of the other document that stand inside it."""
    found = {}
    for u in units:
        found[id(u)] = []
        for c in cut:
            budget.check()
            if _inside(c, u, budget):
                found[id(u)].append(c)
    return found


def _inside(part: Unit, unit: Unit, budget: Budget) -> bool:
    """The part stands in the unit, starting at one of its words or after a sign (a bullet, or
    the hyphen where a page broke a word), never inside a word or a number ("1" is not a part
    of "11"), and ending anywhere: without spaces, because an ending that only gained or lost
    characters is a rewording too. A heading that a paragraph only cites is not part of it: it
    must start the paragraph."""
    if part.kind == "heading" and unit.kind != "heading":
        return unit.squashed.startswith(part.squashed, re.match(r"\W*", unit.squashed).end())
    return _find(unit.squashed, unit.starts, part.squashed, budget)


def _has_sentence(unit: Unit, running: Running, budget: Budget) -> bool:
    """A whole sentence of MIN_WORDS words or more of the unit stands in the running text."""
    for sentence in re.split(r"(?<=[.!?]) ", unit.text):
        budget.check()
        if len(sentence.split()) >= MIN_WORDS and _squash(sentence) in running.text:
            return True
    return False


def _without(unit: Unit, parts: list[Unit], budget: Budget) -> list[str]:
    text = f" {unit.text} "
    for part in parts:
        budget.check()
        text = text.replace(f" {part.text} ", " ", 1)
    return text.split()


def _pairs(added, removed, parts_old, parts_new, budget):
    """(similarity, distance, new, old) of the paragraphs similar enough to be the same one: the
    best MAX_PAIRS of them, the most similar first."""
    olds = [(o, words, Counter(words)) for o in removed
            for words in [_without(o, parts_new[id(o)], budget)]]  # fmt: skip

    def similar():
        for n in added:
            words = _without(n, parts_old[id(n)], budget)
            count = Counter(words)
            for o, old_words, old_count in olds:
                budget.check()
                total = len(words) + len(old_words)
                smaller = min(len(words), len(old_words))
                # The words in common, in any order, are at least those in common in order.
                if not smaller or 2 * smaller < SIMILAR * total:
                    continue
                if 2 * (count & old_count).total() < SIMILAR * total:
                    continue
                ratio = _matcher(old_words, words, budget).ratio()
                if ratio >= SIMILAR:
                    yield ratio, abs(n.order - o.order), n, o

    return heapq.nsmallest(MAX_PAIRS, similar(), key=lambda p: (-p[0], p[1]))


def _join(units: list[Unit]) -> Unit:
    units = sorted(units, key=lambda u: u.order)
    if len(units) == 1:
        return units[0]
    first = units[0]
    ids = [i for u in units for i in u.ids]
    return Unit(ids, first.kind, first.section, [w for u in units for w in u.words], first.order)


class _Matcher(SequenceMatcher):
    """A SequenceMatcher that checks the budget before each search for the longest match, which
    it makes very many times in a text that repeats few words."""

    def __init__(self, old: list[str], new: list[str], budget: Budget):
        super().__init__(None, old, new, autojunk=False)
        self.budget = budget

    def find_longest_match(self, *args, **kwargs):
        self.budget.check()
        return super().find_longest_match(*args, **kwargs)


def _matcher(old: list[str], new: list[str], budget: Budget) -> SequenceMatcher:
    """One search takes time that grows with the square of the words, and cannot be interrupted:
    refuse the long texts before it starts."""
    budget.check()
    if max(len(old), len(new)) > MAX_WORDS:
        raise TooLong
    return _Matcher(old, new, budget)


def _reworded(new: Unit, old: Unit, budget: Budget) -> Change:
    ratio = _matcher(old.key, new.key, budget).ratio()
    kind = "numbers_only" if _mask(new.text) == _mask(old.text) else "reworded"
    return Change(kind, new, old, ratio)


def _mask(text: str) -> str:
    """The text without its numbers and month names."""
    return re.sub(rf"\d+(?:[.,]\d+)*|\b(?:{_MONTHS})\b", "#", text)

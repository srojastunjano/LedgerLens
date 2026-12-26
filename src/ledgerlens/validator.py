"""Checks on what the reader produced, before anything is stored. Pure: no database."""

import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from ledgerlens.models import Figure, InsiderTrade, ParsedDocument

FILINGS_WITH_FIGURES = {"10-K", "10-K/A", "10-KT", "10-KT/A", "10-Q"}


class Invalid(Exception):
    """The document as a whole cannot be stored. The message says why."""


@dataclass(frozen=True)
class Flag:
    """A quarantine entry: a rejected record (block_seq of its block, if it has one) or a
    warning about the document."""

    stage: str
    reason: str
    record: object | None = None
    block_seq: int | None = None


def validate(
    doc_type: str, parsed: ParsedDocument
) -> tuple[list[Figure], list[InsiderTrade], list[Flag]]:
    """The figures and trades that pass, and a Flag for everything else worth keeping.

    Raises Invalid when the blocks themselves are unusable. Rejected figures and trades are
    left out; their blocks stay."""
    if not parsed.blocks:
        raise Invalid("document has no blocks")
    seen: set[int] = set()
    for b in parsed.blocks:
        if b.seq in seen or (b.parent_seq is not None and b.parent_seq not in seen):
            raise Invalid(f"block {b.seq}: repeated seq or parent_seq not an earlier block")
        seen.add(b.seq)

    flags = [Flag("reader", issue) for issue in parsed.issues]
    figures = []
    for f in parsed.figures:
        if f.block_seq in seen:
            figures.append(f)
        else:
            flags.append(Flag("validator", f"figure points at missing block {f.block_seq}", f))
    trades = []
    for t in parsed.trades:
        if t.block_seq in seen:
            trades.append(t)
        else:
            flags.append(Flag("validator", f"trade points at missing block {t.block_seq}", t))

    figures, conflicting = _drop_conflicting(figures)
    flags += conflicting
    if doc_type in FILINGS_WITH_FIGURES and not parsed.figures:
        flags.append(Flag("validator", f"{doc_type} without any figure"))
    return figures, trades, flags


def _interval(f: Figure) -> tuple[Decimal, Decimal]:
    """The value stands for itself plus or minus half a unit at its decimals (None: exact)."""
    half = 0 if f.decimals is None else Decimal(5) * Decimal(10) ** (-f.decimals - 1)
    return f.value - half, f.value + half


def _drop_conflicting(figures: list[Figure]) -> tuple[list[Figure], list[Flag]]:
    """Tagged figures with the same concept, unit, period and dimensions must have overlapping
    intervals. Every figure whose interval misses another one's is dropped, because we cannot
    tell which is right."""
    groups = defaultdict(list)
    for i, f in enumerate(figures):
        if f.method == "xbrl":
            dims = json.dumps(f.dimensions, sort_keys=True)
            groups[(f.concept, f.unit, f.period_start, f.period_end, dims)].append(i)
    dropped: dict[int, Figure] = {}
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        bounds = {i: _interval(figures[i]) for i in indexes}
        # A figure misses another one's interval exactly when it starts after the lowest end or
        # ends before the highest start, so two extremes decide for the whole group.
        lowest_end = min(indexes, key=lambda i: bounds[i][1])
        highest_start = max(indexes, key=lambda i: bounds[i][0])
        for i in indexes:
            if bounds[i][0] > bounds[lowest_end][1]:
                dropped[i] = figures[lowest_end]
            elif bounds[i][1] < bounds[highest_start][0]:
                dropped[i] = figures[highest_start]
    kept = [f for i, f in enumerate(figures) if i not in dropped]
    flags = [
        Flag(
            "validator",
            f"conflicts with {other.value} (decimals {other.decimals}) in block "
            f"{other.block_seq}: same concept, unit, period and dimensions",
            figures[i],
            figures[i].block_seq,
        )
        for i, other in dropped.items()
    ]
    return kept, flags

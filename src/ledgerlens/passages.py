"""Cut blocks into passages and embed them. A passage is an exact, contiguous part of one block's
text, so it can be quoted; the embedded input is a short context line plus that text."""

import re
from dataclasses import dataclass

import psycopg

FORM4_TYPES = ("4", "4/A")  # their row tables are queried through insider_trades
MIN_WORDS = 4  # a block with fewer words (of 2+ letters) means nothing alone: "Table of Contents"
HEADER_CHARS = 300
CACHE_MAX = 5_000  # embeddings kept for reuse, about 10 MB; the oldest are dropped first
WORD = re.compile(r"[^\W\d_]{2,}")
SENTENCE_END = re.compile(r"(?<=[.!?])[\"”’)]*\s+(?=[A-Z0-9“\"(•])")
SPACE = re.compile(r"\s+")
CLAIM = """
SELECT d.id, e.name, d.doc_type, d.period_end, d.published_at
FROM documents d JOIN entities e ON e.id = d.entity_id
WHERE d.status = 'parsed' AND d.indexed_at IS NULL
ORDER BY d.published_at DESC, d.id DESC LIMIT 1 FOR UPDATE OF d SKIP LOCKED
"""


@dataclass(frozen=True)
class Passage:
    block_id: int
    seq: int
    context: str  # put in front of `text` when embedding
    text: str  # an exact part of the block's text


def is_skipped(kind: str, doc_type: str, text: str) -> bool:
    """Blocks that get no passage: Form 4 row tables, and fragments with too few words to mean
    anything alone (page numbers, stray symbols, 'Table of Contents')."""
    if kind == "table" and doc_type in FORM4_TYPES:
        return True
    return len(WORD.findall(text)) < MIN_WORDS


def context_line(name: str, doc_type: str, period_end, published_at, section: str | None) -> str:
    when = f"period ended {period_end}" if period_end else f"filed {published_at:%Y-%m-%d}"
    return f"{name}, {doc_type}, {when}" + (f". {section}" if section else "")


def split_block(block_id: int, kind: str, text: str, context: str, embedder) -> list[Passage]:
    """One passage if the block fits the model, else parts cut at sentence or table row
    boundaries (words, then characters, if a piece has none). Every part fits the model's limit
    together with its context; a table's later parts carry its first row in the context."""
    limit = embedder.limit
    first = context
    later = context
    if kind == "table":
        later += "\nColumns: " + text.split("\n", 1)[0][:HEADER_CHARS]

    def fits(ctx: str, part: str) -> bool:
        return embedder.count([f"{ctx}\n{part}"])[0] <= limit

    if fits(first, text):
        return [Passage(block_id, 0, first, text)]
    if not fits(later, ""):
        raise ValueError(f"the context of block {block_id} alone exceeds {limit} tokens")
    if kind == "table":
        boundaries = [m.end() for m in re.finditer("\n", text)]
    else:
        boundaries = [m.end() for m in SENTENCE_END.finditer(text)]
    tiers = [boundaries, [m.end() for m in SPACE.finditer(text)], list(range(1, len(text)))]
    passages: list[Passage] = []
    start = 0
    while start < len(text):
        ctx = first if not passages else later
        end = len(text)
        if not fits(ctx, text[start:].strip()):
            for tier in tiers:
                cuts = [c for c in tier if c > start]
                lo, hi = 0, len(cuts)  # the largest cut whose part fits; cuts[lo - 1]
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if fits(ctx, text[start : cuts[mid - 1]].strip()):
                        lo = mid
                    else:
                        hi = mid - 1
                if lo:
                    end = cuts[lo - 1]
                    break
        part = text[start:end].strip()
        if part:
            passages.append(Passage(block_id, len(passages), ctx, part))
        start = end
    return passages


def index_pending(conn: psycopg.Connection, embedder, limit: int | None = None) -> dict[str, int]:
    """Create passages for parsed documents whose indexed_at is NULL, newest published first.
    Each document is claimed with FOR UPDATE SKIP LOCKED and done in one transaction, committed
    on its own (this also commits anything the caller had pending on `conn`). Returns counts.
    Identical embedded input is embedded once while it is among the last CACHE_MAX embedded."""
    counts = dict.fromkeys(("documents", "passages", "skipped", "embedded"), 0)
    cache: dict[str, object] = {}
    while limit is None or counts["documents"] < limit:
        row = conn.execute(CLAIM).fetchone()
        if row is None:
            break
        doc_id, name, doc_type, period_end, published_at = row
        conn.execute(
            "DELETE FROM passages WHERE block_id IN (SELECT id FROM blocks WHERE document_id = %s)",
            (doc_id,),
        )
        passages: list[Passage] = []
        blocks = conn.execute(
            "SELECT id, kind, section, text FROM blocks "
            "WHERE document_id = %s AND kind IN ('paragraph', 'table') ORDER BY seq",
            (doc_id,),
        ).fetchall()
        for block_id, kind, section, text in blocks:
            if is_skipped(kind, doc_type, text):
                counts["skipped"] += 1
                continue
            context = context_line(name, doc_type, period_end, published_at, section)
            passages += split_block(block_id, kind, text, context, embedder)
        inputs = [f"{p.context}\n{p.text}" for p in passages]
        todo = list(dict.fromkeys(i for i in inputs if i not in cache))
        for text, vector in zip(todo, embedder.embed(todo), strict=True):
            cache[text] = vector
        counts["embedded"] += len(todo)
        conn.cursor().executemany(
            "INSERT INTO passages (block_id, seq, text, context, embedding, embedding_model) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            [
                (p.block_id, p.seq, p.text, p.context, cache[i], embedder.name)
                for p, i in zip(passages, inputs, strict=True)
            ],
        )
        conn.execute("UPDATE documents SET indexed_at = now() WHERE id = %s", (doc_id,))
        while len(cache) > CACHE_MAX:
            del cache[next(iter(cache))]  # dicts keep insertion order: the oldest goes first
        conn.commit()
        counts["documents"] += 1
        counts["passages"] += len(passages)
    conn.commit()
    return counts

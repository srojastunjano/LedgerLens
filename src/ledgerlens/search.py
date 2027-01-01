"""Hybrid search over passages: meaning (vector) and keywords (full text), fused by rank."""

from dataclasses import dataclass
from datetime import date, datetime

import psycopg

from ledgerlens.embedding import get_embedder

RRF_K = 60  # reciprocal rank fusion: a hit at rank r scores 1 / (RRF_K + r) in each ranking
FROM = "FROM passages p JOIN blocks b ON b.id = p.block_id JOIN documents d ON d.id = b.document_id"


@dataclass(frozen=True)
class Hit:
    passage_id: int
    block_id: int
    block_ref: str  # the lasting public code
    document_id: int
    entity_name: str
    doc_type: str
    title: str | None
    published_at: datetime
    period_end: date | None
    section: str | None
    page: int | None
    anchor: str
    url: str
    text: str
    score: float
    other_document_ids: list[int]  # newer-to-older documents that contain the same text


def search(
    conn: psycopg.Connection,
    query: str,
    *,
    entity_id: int | None = None,
    doc_types: list[str] | None = None,
    published_from: date | None = None,
    published_to: date | None = None,
    limit: int = 10,
    embedder=None,
) -> list[Hit]:
    """The best `limit` passages for `query`, by reciprocal rank fusion of the vector and the
    full-text ranking. Filters: one entity, document types, and an inclusive range of published
    dates (UTC). Identical text appears once, from the most recently published document that has
    it; the other documents are in other_document_ids. Safe to call with any query string."""
    query = query.replace("\x00", " ").strip()
    if not query or limit < 1:
        return []
    where, params = [], {}
    if entity_id is not None:
        where.append("d.entity_id = %(entity_id)s")
        params["entity_id"] = entity_id
    if doc_types:
        where.append("d.doc_type = ANY(%(doc_types)s)")
        params["doc_types"] = list(doc_types)
    if published_from is not None:
        where.append("(d.published_at AT TIME ZONE 'UTC')::date >= %(published_from)s")
        params["published_from"] = published_from
    if published_to is not None:
        where.append("(d.published_at AT TIME ZONE 'UTC')::date <= %(published_to)s")
        params["published_to"] = published_to
    pool = max(100, 5 * limit)
    vector = (embedder or get_embedder()).embed_query(query)

    with conn.transaction():
        by_meaning = _by_meaning(conn, vector, where, params, pool)
        by_keywords = _by_keywords(conn, query, where, params, pool)
        scores: dict[str, float] = {}
        for ranking in (by_meaning, by_keywords):
            for rank, digest in enumerate(dict.fromkeys(ranking), start=1):  # each text once
                scores[digest] = scores.get(digest, 0) + 1 / (RRF_K + rank)
        best = sorted(scores, key=lambda digest: -scores[digest])[:limit]
        return _hits(conn, best, scores, where, params)


def _by_meaning(conn, vector, where, params, pool) -> list[str]:
    """md5 of the text of the closest passages, closest first. Exact: every passage that passes
    the filters is compared with the question, so nothing the question is close to can be missed
    (on real questions an approximate index shared only about 70% of the real top 10)."""
    source = f"{FROM} WHERE {' AND '.join(where)}" if where else "FROM passages p"
    # `+ 0` is not the bare operator, so no approximate index on the column is ever used.
    rows = conn.execute(
        "SELECT md5(p.text) FROM passages p "
        f"JOIN (SELECT p.id, p.embedding <=> %(vector)s dist {source} "
        "ORDER BY (p.embedding <=> %(vector)s) + 0 LIMIT %(pool)s) s ON s.id = p.id "
        "ORDER BY s.dist",
        params | {"vector": vector, "pool": pool},
    ).fetchall()
    return [digest for (digest,) in rows]


def _by_keywords(conn, query, where, params, pool) -> list[str]:
    """md5 of the text of the best full-text matches, best first. Any word may match: the
    question's stop words are dropped and the rest is stemmed like the stored text."""
    (lexemes,) = conn.execute(
        "SELECT tsvector_to_array(to_tsvector('english', %s))", (query,)
    ).fetchone()
    if not lexemes:
        return []
    tsquery = " | ".join("'" + w.replace("\\", "\\\\").replace("'", "''") + "'" for w in lexemes)
    rows = conn.execute(
        f"SELECT md5(p.text) {FROM}, to_tsquery('simple', %(tsquery)s) q "
        f"WHERE {' AND '.join([*where, 'p.tsv @@ q'])} "
        "ORDER BY ts_rank(p.tsv, q, 1) DESC, p.id LIMIT %(pool)s",
        params | {"tsquery": tsquery, "pool": pool},
    ).fetchall()
    return [digest for (digest,) in rows]


def _hits(conn, digests, scores, where, params) -> list[Hit]:
    clause = " AND ".join(["md5(p.text) = ANY(%(digests)s)", *where])
    rows = conn.execute(
        "SELECT md5(p.text), p.id, p.block_id, d.ref || '-' || b.ref, d.id, e.name, "
        "d.doc_type, d.title, d.published_at, "
        "d.period_end, b.section, b.page, b.anchor, d.url, p.text "
        f"{FROM} JOIN entities e ON e.id = d.entity_id WHERE {clause} "
        "ORDER BY d.published_at DESC, d.id DESC, p.id",
        params | {"digests": digests},
    ).fetchall()
    found: dict[str, list] = {}
    for row in rows:
        found.setdefault(row[0], []).append(row)
    hits = []
    for digest in digests:
        newest, *rest = found[digest]
        others = list(dict.fromkeys(r[4] for r in rest if r[4] != newest[4]))
        hits.append(Hit(*newest[1:], score=scores[digest], other_document_ids=others))
    return hits

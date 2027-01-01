import hashlib
from datetime import date

import numpy as np
import pytest
from pgvector import Vector

from ledgerlens import search as search_module
from ledgerlens.passages import index_pending
from ledgerlens.search import search
from test_passages import FakeEmbedder, corpus  # noqa: F401

TALC = "Talc litigation claims allege that cosmetic talc products caused cancer."
ROCKET = "The Falcon rocket launched twenty satellites into low orbit this quarter."
DIVIDEND = "The board declared a quarterly cash dividend of one dollar per share."


@pytest.fixture
def indexed(conn, corpus):  # noqa: F811
    """Two companies, each with a few documents, indexed with the fake embedder."""
    docs = {
        "jnj_old": corpus("Pharma Corp", "10-K", "2024-02-01", [("paragraph", "Legal", TALC)]),
        "jnj_new": corpus(
            "Pharma Corp", "10-Q", "2025-05-01",
            [("paragraph", "Legal", TALC), ("paragraph", "Dividends", DIVIDEND)],
        ),
        "space": corpus(
            "Rocket Inc", "10-Q", "2025-06-01",
            [("paragraph", "Launch", ROCKET), ("paragraph", "Dividends", DIVIDEND)],
        ),
    }  # fmt: skip
    index_pending(conn, FakeEmbedder())
    return docs


def find(conn, query, **kw):
    return search(conn, query, embedder=FakeEmbedder(), **kw)


def test_finds_the_passage_by_meaning_and_by_keyword_and_traces_it(conn, indexed):
    [top, *_] = find(conn, "cancer from cosmetic talc")
    assert top.text == TALC
    assert (top.entity_name, top.doc_type, top.section) == ("Pharma Corp", "10-Q", "Legal")
    block = conn.execute(
        "SELECT document_id, anchor, text FROM blocks WHERE id = %s", (top.block_id,)
    ).fetchone()
    assert (block[0], block[1]) == (top.document_id, top.anchor) and TALC in block[2]
    assert top.url.startswith("http://x/") and top.published_at.year == 2025
    assert top.passage_id and top.title and top.page is None and top.period_end is None


def test_identical_text_appears_once_from_the_newest_document(conn, indexed):
    hits = find(conn, "talc litigation")
    assert [h.text for h in hits].count(TALC) == 1
    talc = next(h for h in hits if h.text == TALC)
    assert talc.document_id == indexed["jnj_new"]
    assert talc.other_document_ids == [indexed["jnj_old"]]
    dividend = next(h for h in find(conn, "quarterly cash dividend") if h.text == DIVIDEND)
    assert dividend.document_id == indexed["space"]  # published last
    assert dividend.other_document_ids == [indexed["jnj_new"]]


def test_scores_fall_and_limit_applies(conn, indexed):
    hits = find(conn, "dividend rocket talc", limit=2)
    assert len(hits) == 2 and hits[0].score >= hits[1].score > 0
    assert len(find(conn, "dividend rocket talc", limit=50)) == 3  # three distinct texts


def test_keywords_alone_find_words_that_are_only_in_the_company_name(conn, indexed):
    # the passage text never says "Pharma"; the context line does
    hits = search_module._by_keywords(conn, "Pharma", [], {}, 10)
    assert len(hits) == 3


def test_filters(conn, indexed):
    rocket = conn.execute("SELECT id FROM entities WHERE name = 'Rocket Inc'").fetchone()[0]
    assert {h.entity_name for h in find(conn, "dividend", entity_id=rocket)} == {"Rocket Inc"}
    assert {h.doc_type for h in find(conn, "dividend talc", doc_types=["10-K"])} == {"10-K"}
    both = find(conn, "dividend talc rocket", doc_types=["10-K", "10-Q"])
    assert len(both) == 3
    in_may = find(conn, "dividend talc rocket", published_from=date(2025, 5, 1),
                  published_to=date(2025, 5, 31))  # fmt: skip
    assert {h.document_id for h in in_may} == {indexed["jnj_new"]}
    assert find(conn, "talc", published_to=date(2024, 1, 31)) == []
    # a filtered duplicate comes from the newest document that passes the filter
    old = find(conn, "talc", doc_types=["10-K"])[0]
    assert (old.document_id, old.other_document_ids) == (indexed["jnj_old"], [])


@pytest.mark.parametrize(
    "query",
    [
        "", "   ", "\x00", "the of and", "a & b | !c", "'", '"unbalanced', "O'Brien's", "\\",
        "talc:*", "(((", "select 1; drop table passages; --", "<->", "a" * 5000, "😀 ✓", "10-K",
    ],
)  # fmt: skip
def test_odd_queries_never_cause_an_error(conn, indexed, query):
    assert isinstance(find(conn, query), list)
    assert conn.execute("SELECT count(*) FROM passages").fetchone()[0] == 5


def test_no_match_in_the_words_still_gives_nearest_by_meaning(conn, indexed):
    assert find(conn, "zzzz qqqq") != []  # vector side has no cutoff
    assert find(conn, "") == []


# --- the vector side is exact: an approximate index must never decide the result ---------------


class AxisEmbedder(FakeEmbedder):
    """Every query is the first axis."""

    def embed_query(self, text):
        v = np.zeros(384, dtype=np.float32)
        v[0] = 1
        return v


def fill(conn, doc_id, n, vector_sql, prefix):
    block_id = conn.execute(
        "INSERT INTO blocks (document_id, seq, kind, anchor, text) VALUES (%s, 0, 'paragraph', "
        "'/x', 'block') RETURNING id",
        (doc_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO passages (block_id, seq, text, embedding, embedding_model) "
        f"SELECT %s, g, %s || g, {vector_sql}, 'fake' FROM generate_series(1, %s) g",
        (block_id, prefix, n),
    )


def use_the_index_if_it_can(conn):
    """Add an HNSW index (the schema has none), make the planner prefer it whenever the query
    allows it, and make it poor (it looks at one candidate): any result that still equals the
    exact ranking cannot have come from it."""
    conn.execute("CREATE INDEX ON passages USING hnsw (embedding vector_cosine_ops)")
    conn.execute("SET enable_seqscan = off")
    conn.execute("SET enable_sort = off")
    conn.execute("SET hnsw.ef_search = 1")


def test_a_selective_filter_returns_the_full_limit(conn, corpus):  # noqa: F811
    # Big has 3000 passages next to the query, Small 8 far from it and from all of Big's.
    big = corpus("Big", "10-K", "2025-01-01", [])
    small = corpus("Small", "10-K", "2025-01-01", [])
    near = "('[1,' || repeat('0,', 382) || (random() * 0.1)::text || ']')::vector"
    far = "('[0,1,' || repeat('0,', 381) || (random() * 0.1)::text || ']')::vector"
    fill(conn, big, 3000, near, "filler passage number ")
    fill(conn, small, 8, far, "wanted passage number ")
    conn.execute("ANALYZE passages")
    conn.commit()
    small_entity = conn.execute(
        "SELECT entity_id FROM documents WHERE id = %s", (small,)
    ).fetchone()[0]
    embedder = AxisEmbedder()
    use_the_index_if_it_can(conn)
    # Control: the index alone, filtered afterwards, finds almost none of Small's passages.
    (control,) = conn.execute(
        "SELECT count(*) FROM (SELECT p.id FROM passages p JOIN blocks b ON b.id = p.block_id "
        "JOIN documents d ON d.id = b.document_id WHERE d.id = %s "
        "ORDER BY p.embedding <=> %s LIMIT 8) s",
        (small, Vector(embedder.embed_query("x"))),
    ).fetchone()
    assert control < 8
    hits = search(conn, "q", embedder=embedder, entity_id=small_entity, limit=8)
    assert len(hits) == 8 and all(h.text.startswith("wanted") for h in hits)
    unfiltered = search(conn, "q", embedder=embedder, limit=5)
    assert len(unfiltered) == 5 and all(h.text.startswith("filler") for h in unfiltered)


def test_nearest_by_meaning_equals_a_brute_force_ranking_despite_a_poor_index(conn, corpus):  # noqa: F811
    rng = np.random.default_rng(7)
    docs = [corpus(name, "10-K", "2025-01-01", []) for name in ("One", "Two")]
    entity_of = {}
    unit = rng.normal(size=(1200, 384)).astype(np.float32)
    unit /= np.linalg.norm(unit, axis=1, keepdims=True)
    texts, owners = [], []
    for doc in docs:
        entity_of[doc] = conn.execute(
            "SELECT entity_id FROM documents WHERE id = %s", (doc,)
        ).fetchone()[0]
        block_id = conn.execute(
            "INSERT INTO blocks (document_id, seq, kind, anchor, text) "
            "VALUES (%s, 0, 'paragraph', '/x', 'block') RETURNING id",
            (doc,),
        ).fetchone()[0]
        for seq in range(len(texts), len(texts) + 600):
            text = f"passage {seq}"
            conn.execute(
                "INSERT INTO passages (block_id, seq, text, embedding, embedding_model) "
                "VALUES (%s, %s, %s, %s, 'fake')",
                (block_id, seq, text, Vector(unit[seq])),
            )
            texts.append(text)
            owners.append(entity_of[doc])
    conn.execute("ANALYZE passages")
    conn.commit()
    use_the_index_if_it_can(conn)
    query = rng.normal(size=384).astype(np.float32)
    query /= np.linalg.norm(query)
    distance = 1 - unit @ query
    owners = np.array(owners)
    texts = np.array(texts)
    pool = 100

    # Control: the bare operator, which the index serves, returns far fewer than `pool` rows.
    (reached,) = conn.execute(
        "SELECT count(*) FROM (SELECT id FROM passages ORDER BY embedding <=> %s LIMIT %s) s",
        (Vector(query), pool),
    ).fetchone()
    assert reached < pool

    def digests(mask):
        order = np.argsort(distance[mask])[:pool]
        return [hashlib.md5(t.encode()).hexdigest() for t in texts[mask][order]]

    everything = np.ones(len(texts), dtype=bool)
    assert search_module._by_meaning(conn, Vector(query), [], {}, pool) == digests(everything)
    one = entity_of[docs[0]]
    filtered = search_module._by_meaning(
        conn, Vector(query), ["d.entity_id = %(entity_id)s"], {"entity_id": one}, pool
    )
    assert filtered == digests(owners == one)

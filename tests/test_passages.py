import hashlib
import re

import numpy as np
import pytest

from ledgerlens import passages as passages_module
from ledgerlens.db import connect
from ledgerlens.embedding import CACHE_DIR, Embedder
from ledgerlens.passages import context_line, index_pending, is_skipped, split_block

WORDS = re.compile(r"\w+")


class FakeEmbedder:
    """Counts one token per word plus two. Vectors are hashed bags of words, so texts that share
    words are close. Remembers every text it was asked to embed."""

    name = "fake"

    def __init__(self, limit=512):
        self.limit = limit
        self.embedded = []

    def count(self, texts):
        return [len(t.split()) + 2 for t in texts]

    def embed(self, texts):
        self.embedded += texts
        return [self._vector(t) for t in texts]

    def embed_query(self, text):
        return self._vector(text)

    @staticmethod
    def _vector(text):
        v = np.zeros(384, dtype=np.float32)
        for word in WORDS.findall(text.lower()):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 384] += 1
        return v / (np.linalg.norm(v) or 1)


@pytest.fixture
def corpus(conn):
    """add(name, doc_type, published, blocks, ...) stores a parsed document of a (new or named)
    company with blocks [(kind, section, text)], committed because indexing commits. Everything
    is removed afterwards."""
    entities = {}

    def add(name, doc_type, published, blocks, period_end=None, status="parsed"):
        if name not in entities:
            entities[name] = conn.execute(
                "INSERT INTO entities (kind, name, country) VALUES ('company', %s, 'US') "
                "RETURNING id",
                (name,),
            ).fetchone()[0]
        n = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        doc_id = conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, title, "
            "url, published_at, period_end, status) "
            "VALUES (%s, 'edgar', %s, 'f', %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                entities[name],
                f"d{n}",
                doc_type,
                f"{doc_type} of {name}",
                f"http://x/{n}",
                published,
                period_end,
                status,
            ),
        ).fetchone()[0]
        for seq, (kind, section, text) in enumerate(blocks):
            conn.execute(
                "INSERT INTO blocks (document_id, seq, kind, section, anchor, text) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (doc_id, seq, kind, section, f"/*[{seq}]" if kind != "fact" else f"#f{seq}", text),
            )
        conn.commit()
        return doc_id

    add.entities = entities
    yield add
    conn.rollback()
    conn.execute("DELETE FROM documents")
    conn.execute("DELETE FROM entities")
    conn.commit()


def passages(conn, doc_id=None):
    return conn.execute(
        "SELECT p.block_id, p.seq, p.context, p.text FROM passages p JOIN blocks b "
        "ON b.id = p.block_id WHERE %s::bigint IS NULL OR b.document_id = %s "
        "ORDER BY b.document_id, b.seq, p.seq",
        (doc_id, doc_id),
    ).fetchall()


def sentence(i):
    return f"Sentence number {i} says something about revenue."  # 8 words


# --- skipping ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind, doc_type, text, skipped",
    [
        ("paragraph", "10-K", "Table of Contents", True),
        ("paragraph", "10-K", "F-96", True),
        ("paragraph", "10-K", "2026 Proxy Statement 37", True),
        ("paragraph", "10-K", "■ • —", True),
        ("paragraph", "10-K", "Revenue grew five percent.", False),
        ("table", "10-K", "Net sales | 100 | 90\nCost of goods | 40 | 35", False),
        ("table", "4", "Form | 4\nSecurity | Class A Common Stock\nShares | 100", True),
        ("table", "4/A", "Form | 4\nSecurity | Class A Common Stock\nShares | 100", True),
        ("paragraph", "4", "F1: The options are fully vested and exercisable.", False),
    ],
)
def test_which_blocks_are_skipped(kind, doc_type, text, skipped):
    assert is_skipped(kind, doc_type, text) == skipped


# --- splitting -----------------------------------------------------------------------------


def parts(kind, text, limit=40, context="Acme, 10-K, filed 2025-01-01. Part I"):
    return split_block(1, kind, text, context, FakeEmbedder(limit))


def test_a_block_that_fits_is_one_passage_with_exactly_its_text():
    [p] = parts("paragraph", "Short paragraph about revenue growth.")
    assert (p.seq, p.text) == (0, "Short paragraph about revenue growth.")


def test_long_paragraph_is_cut_at_sentences_into_exact_parts_that_fit():
    text = " ".join(sentence(i) for i in range(30))
    result = parts("paragraph", text)
    assert len(result) > 3 and [p.seq for p in result] == list(range(len(result)))
    for p in result:
        assert p.text in text and p.text.endswith("revenue.") and p.text.startswith("Sentence")
        assert FakeEmbedder().count([f"{p.context}\n{p.text}"])[0] <= 40
    assert " ".join(p.text for p in result) == text  # nothing lost, nothing repeated


def test_a_table_is_cut_at_rows_and_later_parts_carry_the_header_row():
    rows = ["(Dollars in Millions) | 2025 | 2024"] + [
        f"Item {i} | {i * 10} | {i * 9}" for i in range(40)
    ]
    text = "\n".join(rows)
    result = parts("table", text)
    assert len(result) > 3
    assert "Columns" not in result[0].context
    for p in result[1:]:
        assert p.context.endswith("Columns: (Dollars in Millions) | 2025 | 2024")
    for p in result:
        assert p.text in text and all(line in rows for line in p.text.split("\n"))
        assert FakeEmbedder().count([f"{p.context}\n{p.text}"])[0] <= 40
    assert "\n".join(p.text for p in result) == text


def test_text_without_sentence_ends_is_cut_at_words_then_characters():
    words = " ".join(f"word{i}" for i in range(100))
    result = parts("paragraph", words)
    assert " ".join(p.text for p in result) == words
    assert all(not p.text.startswith("rd") and not p.text.endswith("wo") for p in result)


def test_character_cuts_when_the_tokenizer_counts_characters():
    class PerCharacter(FakeEmbedder):
        def count(self, texts):
            return [len(t) for t in texts]

    result = split_block(1, "paragraph", "abcdefghij" * 10, "ctx", PerCharacter(limit=20))
    assert "".join(p.text for p in result) == "abcdefghij" * 10
    assert all(len(p.context) + 1 + len(p.text) <= 20 for p in result)


def test_context_that_alone_exceeds_the_limit_is_an_error():
    with pytest.raises(ValueError):
        parts("paragraph", "word " * 100, limit=5)


def test_context_line():
    assert context_line("Acme", "10-K", "2025-12-31", None, "Part I > Item 1") == (
        "Acme, 10-K, period ended 2025-12-31. Part I > Item 1"
    )
    from datetime import datetime

    assert (
        context_line("Acme", "8-K", None, datetime(2025, 3, 4), None)
        == "Acme, 8-K, filed 2025-03-04"
    )


# --- indexing ------------------------------------------------------------------------------

LONG = "Revenue grew because of strong demand in every region we serve."


def test_indexing_makes_passages_from_paragraphs_and_tables_only(conn, corpus):
    doc = corpus(
        "Acme", "10-K", "2025-02-01",
        [
            ("heading", "Business", "Business"),
            ("paragraph", "Business", LONG),
            ("paragraph", "Business", "Table of Contents"),
            ("table", "Business", "Region | Sales\nEurope | 100\nAsia | 200\nAmericas | 300"),
            ("fact", "Business", "100"),
        ],
        period_end="2024-12-31",
    )  # fmt: skip
    embedder = FakeEmbedder()
    counts = index_pending(conn, embedder)
    assert counts == {"documents": 1, "passages": 2, "skipped": 1, "embedded": 2}
    rows = passages(conn, doc)
    assert [(r[1], r[3]) for r in rows][0] == (0, LONG)
    assert rows[0][2] == "Acme, 10-K, period ended 2024-12-31. Business"
    assert rows[1][3].startswith("Region | Sales")
    assert conn.execute("SELECT indexed_at IS NOT NULL FROM documents").fetchone()[0]
    model, dim = conn.execute(
        "SELECT embedding_model, vector_dims(embedding) FROM passages LIMIT 1"
    ).fetchone()
    assert (model, dim) == ("fake", 384)
    assert embedder.embedded[0] == f"{rows[0][2]}\n{LONG}"


def test_a_second_run_adds_nothing(conn, corpus):
    corpus("Acme", "10-K", "2025-02-01", [("paragraph", "S", LONG)])
    index_pending(conn, FakeEmbedder())
    again = FakeEmbedder()
    assert index_pending(conn, again) == dict.fromkeys(
        ("documents", "passages", "skipped", "embedded"), 0
    )
    assert again.embedded == [] and len(passages(conn)) == 1


def test_only_parsed_documents_are_indexed_newest_first_and_limit_applies(conn, corpus):
    blocks = [("paragraph", "S", LONG)]
    old = corpus("Acme", "10-K", "2024-02-01", blocks)
    new = corpus("Acme", "10-Q", "2025-05-01", blocks)
    corpus("Acme", "10-Q", "2025-08-01", blocks, status="downloaded")
    assert index_pending(conn, FakeEmbedder(), limit=1)["documents"] == 1
    assert {
        r[0] for r in conn.execute("SELECT id FROM documents WHERE indexed_at IS NOT NULL")
    } == {new}
    assert index_pending(conn, FakeEmbedder())["documents"] == 1
    assert {
        r[0] for r in conn.execute("SELECT id FROM documents WHERE indexed_at IS NOT NULL")
    } == {old, new}


def test_form4_rows_are_not_indexed_but_footnotes_and_remarks_are(conn, corpus):
    doc = corpus(
        "Acme", "4", "2025-02-01",
        [
            ("table", "Table I", "Form | 4\nSecurity | Class A Common Stock\nShares | 100"),
            ("paragraph", "Footnotes", "F1: The options are fully vested and exercisable."),
            ("paragraph", "Remarks", "Remarks about this particular filing and its purpose."),
        ],
    )  # fmt: skip
    counts = index_pending(conn, FakeEmbedder())
    assert (counts["passages"], counts["skipped"]) == (2, 1)
    assert [r[2].split(". ")[-1] for r in passages(conn, doc)] == ["Footnotes", "Remarks"]


def test_identical_input_is_embedded_once_across_documents(conn, corpus):
    blocks = [("paragraph", "S", LONG), ("paragraph", "S", LONG), ("paragraph", "T", LONG)]
    corpus("Acme", "10-Q", "2025-05-01", blocks, period_end="2025-03-31")
    corpus("Acme", "10-Q", "2025-05-01", blocks, period_end="2025-03-31")  # same context
    embedder = FakeEmbedder()
    counts = index_pending(conn, embedder)
    assert (counts["passages"], counts["embedded"], len(embedder.embedded)) == (6, 2, 2)
    assert len(passages(conn)) == 6


def test_the_reuse_cache_is_bounded_and_forgets_the_oldest_first(conn, corpus, monkeypatch):
    monkeypatch.setattr(passages_module, "CACHE_MAX", 2)
    blocks = [("paragraph", "S", f"{LONG} {word}") for word in ("alpha", "beta", "gamma")]
    corpus("Acme", "10-Q", "2025-05-01", blocks, period_end="2025-03-31")
    corpus("Acme", "10-Q", "2025-05-01", blocks, period_end="2025-03-31")
    embedder = FakeEmbedder()
    counts = index_pending(conn, embedder)
    # the first document embeds three; only the last two stay, so the second embeds "alpha" again
    assert (counts["passages"], counts["embedded"]) == (6, 4)
    assert embedder.embedded[3].endswith("alpha")
    assert len(passages(conn)) == 6


def test_a_rewritten_document_is_indexed_again_without_duplicates(conn, corpus):
    doc = corpus("Acme", "10-K", "2025-02-01", [("paragraph", "S", LONG)])
    index_pending(conn, FakeEmbedder())
    conn.execute(
        "UPDATE documents SET indexed_at = NULL WHERE id = %s", (doc,)
    )  # as the processor does
    conn.commit()
    assert index_pending(conn, FakeEmbedder())["passages"] == 1
    assert len(passages(conn)) == 1


def test_a_document_locked_by_another_session_is_left_to_it(conn, corpus, test_url):
    doc = corpus("Acme", "10-K", "2025-02-01", [("paragraph", "S", LONG)])
    with connect(test_url) as other:
        other.execute("SELECT id FROM documents WHERE id = %s FOR UPDATE", (doc,))
        assert index_pending(conn, FakeEmbedder())["documents"] == 0
        other.rollback()
    assert index_pending(conn, FakeEmbedder())["documents"] == 1


def test_a_failure_leaves_the_document_unindexed_and_without_passages(conn, corpus):
    corpus("Acme", "10-K", "2025-02-01", [("paragraph", "S", LONG)])

    class Broken(FakeEmbedder):
        def embed(self, texts):
            raise RuntimeError("model crashed")

    with pytest.raises(RuntimeError):
        index_pending(conn, Broken())
    conn.rollback()
    assert conn.execute("SELECT count(*) FROM passages").fetchone()[0] == 0
    assert conn.execute("SELECT indexed_at FROM documents").fetchone()[0] is None


def test_long_blocks_are_split_and_every_part_is_stored_within_the_limit(conn, corpus):
    text = " ".join(sentence(i) for i in range(60))
    doc = corpus("Acme", "10-K", "2025-02-01", [("paragraph", "S", text)])
    embedder = FakeEmbedder(limit=60)
    index_pending(conn, embedder)
    rows = passages(conn, doc)
    assert len(rows) > 5
    assert all(r[3] in text for r in rows)
    assert all(embedder.count([f"{r[2]}\n{r[3]}"])[0] <= 60 for r in rows)


def test_search_text_includes_company_and_section_words_at_lower_weight(conn, corpus):
    corpus("Zebracorp", "10-K", "2025-02-01", [("paragraph", "Risk Factors", LONG)])
    index_pending(conn, FakeEmbedder())
    both = conn.execute(
        "SELECT count(*) FROM passages WHERE tsv @@ to_tsquery('english', 'zebracorp & risk')"
    ).fetchone()[0]
    assert both == 1


# --- the real model (skipped unless it is already downloaded) ------------------------------


@pytest.mark.skipif(
    not any(CACHE_DIR.glob("models--*bge-small-en-v1.5*")), reason="model not downloaded"
)
def test_real_model_never_truncates_and_fills_the_vector_column(conn, corpus):
    text = " ".join(
        f"In {2000 + i} the company reported net earnings of ${i}.5 billion driven by growth."
        for i in range(120)
    )
    doc = corpus("Acme", "10-K", "2025-02-01", [("paragraph", "Item 7 > Results", text)])
    embedder = Embedder()
    assert embedder.count([text])[0] > embedder.limit
    index_pending(conn, embedder)
    rows = passages(conn, doc)
    assert len(rows) >= 2
    assert max(embedder.count([f"{r[2]}\n{r[3]}"])[0] for r in rows) <= embedder.limit
    assert all(r[3] in text for r in rows)

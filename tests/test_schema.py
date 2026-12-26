from datetime import date, datetime, timezone

import psycopg
import pytest
from pgvector import Vector

from ledgerlens.config import Settings
from ledgerlens.db import migrate


def add_entity(conn, kind="company", fund_kind=None):
    return conn.execute(
        "INSERT INTO entities (kind, name, country, fund_kind) VALUES (%s, 'Acme', 'US', %s) "
        "RETURNING id",
        (kind, fund_kind),
    ).fetchone()[0]


def add_document(conn, entity_id, source_doc_id, published_at):
    return conn.execute(
        "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, url, "
        "published_at) VALUES (%s, 'edgar', %s, %s, '10-K', 'http://x', %s) RETURNING id",
        (entity_id, source_doc_id, source_doc_id, published_at),
    ).fetchone()[0]


def add_block(conn, document_id, seq=0):
    return conn.execute(
        "INSERT INTO blocks (document_id, seq, kind, anchor, text) "
        "VALUES (%s, %s, 'table', '#t', 'text') RETURNING id",
        (document_id, seq),
    ).fetchone()[0]


FIGURE_SQL = (
    "INSERT INTO figures (entity_id, block_id, concept, value, unit, period_start, period_end, "
    "method) VALUES (%s, %s, 'us-gaap:Revenues', %s, 'USD', %s, '2023-12-31', 'xbrl') "
    "RETURNING id"
)


def add_figure(conn, entity_id, block_id, value=100, period_start=date(2023, 1, 1)):
    return conn.execute(FIGURE_SQL, (entity_id, block_id, value, period_start)).fetchone()[0]


def add_passage(conn, block_id, seq=0):
    return conn.execute(
        "INSERT INTO passages (block_id, seq, text, embedding, embedding_model) "
        "VALUES (%s, %s, 'revenue grew strongly', %s, 'test') RETURNING id",
        (block_id, seq, Vector([0.1] * 384)),
    ).fetchone()[0]


def test_figure_requires_valid_block(conn):
    entity = add_entity(conn)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
        add_figure(conn, entity, 999999)
    with pytest.raises(psycopg.errors.NotNullViolation), conn.transaction():
        add_figure(conn, entity, None)


def test_passage_requires_valid_block(conn):
    with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
        add_passage(conn, 999999)
    with pytest.raises(psycopg.errors.NotNullViolation), conn.transaction():
        add_passage(conn, None)


@pytest.mark.parametrize("period_start", [date(2023, 1, 1), None])
def test_same_figure_for_same_block_cannot_repeat(conn, period_start):
    entity = add_entity(conn)
    doc = add_document(conn, entity, "a", datetime(2024, 2, 1, tzinfo=timezone.utc))
    block = add_block(conn, doc)
    add_figure(conn, entity, block, period_start=period_start)
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        add_figure(conn, entity, block, value=200, period_start=period_start)


def test_current_figures_returns_restated_value(conn):
    entity = add_entity(conn)
    old_doc = add_document(conn, entity, "old", datetime(2024, 2, 1, tzinfo=timezone.utc))
    new_doc = add_document(conn, entity, "new", datetime(2025, 2, 1, tzinfo=timezone.utc))
    add_figure(conn, entity, add_block(conn, old_doc), value=100)
    add_figure(conn, entity, add_block(conn, new_doc), value=90)

    assert conn.execute(
        "SELECT value FROM current_figures WHERE entity_id = %s", (entity,)
    ).fetchall() == [(90,)]
    assert conn.execute(
        "SELECT value FROM figures WHERE entity_id = %s ORDER BY value", (entity,)
    ).fetchall() == [(90,), (100,)]


def test_deleting_blocks_removes_figures_and_passages(conn):
    entity = add_entity(conn)
    doc = add_document(conn, entity, "a", datetime(2024, 2, 1, tzinfo=timezone.utc))
    block = add_block(conn, doc)
    add_figure(conn, entity, block)
    add_passage(conn, block)
    assert conn.execute(
        "SELECT count(*) FROM passages WHERE tsv @@ to_tsquery('english', 'revenue')"
    ).fetchone() == (1,)

    conn.execute("DELETE FROM blocks WHERE document_id = %s", (doc,))

    assert conn.execute("SELECT count(*) FROM figures").fetchone() == (0,)
    assert conn.execute("SELECT count(*) FROM passages").fetchone() == (0,)


def test_fund_kind_only_for_funds(conn):
    add_entity(conn, kind="fund", fund_kind="etf")
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        add_entity(conn, kind="company", fund_kind="etf")


def test_migrate_is_idempotent(test_url, conn):
    before = conn.execute("SELECT name FROM schema_migrations ORDER BY name").fetchall()
    assert before
    assert migrate(test_url) == []
    assert conn.execute("SELECT name FROM schema_migrations ORDER BY name").fetchall() == before


def test_sec_user_agent_fails_only_when_read(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    settings = Settings()
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        _ = settings.sec_user_agent
    monkeypatch.setenv("SEC_USER_AGENT", "LedgerLens test@example.com")
    assert settings.sec_user_agent == "LedgerLens test@example.com"

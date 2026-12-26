CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE entities (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('company', 'fund')),
    name text NOT NULL,
    country char(2) NOT NULL CHECK (country ~ '^[A-Z]{2}$'),
    fund_kind text,
    CHECK (fund_kind IS NULL OR kind = 'fund')
);

CREATE TABLE entity_identifiers (
    entity_id bigint NOT NULL REFERENCES entities (id) ON DELETE CASCADE,
    scheme text NOT NULL,
    value text NOT NULL,
    PRIMARY KEY (scheme, value)
);
CREATE INDEX ON entity_identifiers (entity_id);

CREATE TABLE watchlist (
    entity_id bigint PRIMARY KEY REFERENCES entities (id) ON DELETE CASCADE,
    added_at timestamptz NOT NULL DEFAULT now(),
    backfill_years integer NOT NULL DEFAULT 5 CHECK (backfill_years >= 0),
    doc_types text[],  -- NULL: the defaults for the entity's country
    active boolean NOT NULL DEFAULT true
);

-- One row per file. Also the download queue.
CREATE TABLE documents (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_id bigint NOT NULL REFERENCES entities (id),
    source text NOT NULL,
    source_doc_id text NOT NULL,
    filing_ref text NOT NULL,
    doc_type text NOT NULL,
    title text,
    url text NOT NULL,
    published_at timestamptz NOT NULL,
    period_end date,
    sha256 text,
    storage_path text,
    content_type text,
    fetched_at timestamptz,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'downloaded', 'parsed', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    UNIQUE (source, source_doc_id)
);
CREATE INDEX ON documents (status, next_attempt_at);
CREATE INDEX ON documents (entity_id, published_at);
CREATE INDEX ON documents (filing_ref);

-- Deleting a document or its blocks removes the figures and passages built on them.
CREATE TABLE blocks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id bigint NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    seq integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('heading', 'paragraph', 'table', 'fact')),
    section text,
    page integer,
    anchor text NOT NULL,
    text text NOT NULL,
    table_data jsonb,
    UNIQUE (document_id, seq)
);

CREATE TABLE figures (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity_id bigint NOT NULL REFERENCES entities (id),
    block_id bigint NOT NULL REFERENCES blocks (id) ON DELETE CASCADE,
    concept text NOT NULL,
    label text,
    value numeric NOT NULL,
    unit text NOT NULL,
    period_start date,  -- NULL: an instant
    period_end date NOT NULL,
    dimensions jsonb NOT NULL DEFAULT '{}',
    decimals integer,
    method text NOT NULL CHECK (method IN ('xbrl', 'structured', 'rule', 'llm')),
    CHECK (period_start IS NULL OR period_start <= period_end),
    -- NULLS NOT DISTINCT so two instants (NULL period_start) still collide.
    UNIQUE NULLS NOT DISTINCT (block_id, concept, unit, period_start, period_end, dimensions)
);
CREATE INDEX ON figures (entity_id, concept);

CREATE TABLE passages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    block_id bigint NOT NULL REFERENCES blocks (id) ON DELETE CASCADE,
    seq integer NOT NULL,
    text text NOT NULL,
    embedding vector(384) NOT NULL,
    embedding_model text NOT NULL,
    tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    UNIQUE (block_id, seq)
);
CREATE INDEX ON passages USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ON passages USING gin (tsv);

-- A deleted block must not stop its quarantine rows from being kept.
CREATE TABLE quarantine (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    document_id bigint NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
    block_id bigint REFERENCES blocks (id) ON DELETE SET NULL,
    stage text NOT NULL,
    reason text NOT NULL,
    payload jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz
);
CREATE INDEX ON quarantine (document_id);

-- Latest value per fact: the figure from the most recently published document.
-- Restated older values stay in figures.
CREATE VIEW current_figures AS
SELECT DISTINCT ON (f.entity_id, f.concept, f.unit, f.period_start, f.period_end, f.dimensions)
    f.*, b.document_id, d.published_at
FROM figures f
JOIN blocks b ON b.id = f.block_id
JOIN documents d ON d.id = b.document_id
ORDER BY f.entity_id, f.concept, f.unit, f.period_start, f.period_end, f.dimensions,
    d.published_at DESC, d.id DESC, f.id DESC;

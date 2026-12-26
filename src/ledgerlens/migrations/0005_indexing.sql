-- Marker for `index`: NULL means the document's passages are missing or out of date. The
-- processor sets it to NULL whenever it writes the document's blocks.
ALTER TABLE documents ADD COLUMN indexed_at timestamptz;

-- The text put in front of a passage when it is embedded (company, document type, period or
-- date, section path; for later parts of a long table also its header row). Only `text` can be
-- quoted; `context` makes the keyword side find words that are only in the company name or the
-- section heading, at a lower weight than words in the passage itself.
ALTER TABLE passages ADD COLUMN context text NOT NULL DEFAULT '';
ALTER TABLE passages DROP COLUMN tsv;
ALTER TABLE passages ADD COLUMN tsv tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('english', context), 'C') || setweight(to_tsvector('english', text), 'A')
) STORED;
CREATE INDEX ON passages USING gin (tsv);

-- Finds the same text in other documents without comparing whole texts.
CREATE INDEX ON passages (md5(text));

-- The public code of a block, `<documents.ref>-<blocks.ref>`, for example
-- 3f9a1c0b7d2e-91be04c7aa56. It names a place in an official document, so it stays the same when
-- the document is processed again and the place is still there. Row ids do not.
-- IMMUTABLE is right although convert_to() is only STABLE: the database is always UTF-8.
CREATE FUNCTION ref_of(t text) RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT left(encode(sha256(convert_to(t, 'UTF8')), 'hex'), 12)
$$;

-- Not unique: two watched companies may hold the same document (0007).
ALTER TABLE documents
    ADD COLUMN ref text NOT NULL GENERATED ALWAYS AS (ref_of(source || ' ' || source_doc_id)) STORED;
CREATE INDEX ON documents (ref);

-- Blocks of one element share its anchor (paragraphs parted by <br><br>): 1, 2, ... in order.
ALTER TABLE blocks ADD COLUMN anchor_n integer NOT NULL DEFAULT 1;
UPDATE blocks b SET anchor_n = r.n
FROM (SELECT id, row_number() OVER (PARTITION BY document_id, anchor ORDER BY seq) AS n
      FROM blocks) r
WHERE r.id = b.id AND r.n > 1;
ALTER TABLE blocks ADD COLUMN ref text NOT NULL GENERATED ALWAYS AS (
    ref_of(CASE WHEN anchor_n = 1 THEN anchor ELSE anchor || ' ' || anchor_n END)
) STORED;
ALTER TABLE blocks ADD UNIQUE (document_id, ref);

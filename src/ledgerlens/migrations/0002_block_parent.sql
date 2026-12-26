-- A fact block points at the table or paragraph block that contains it.
-- Deleting a block removes the fact blocks under it, like its figures and passages.
ALTER TABLE blocks ADD COLUMN parent_seq integer;
ALTER TABLE blocks ADD FOREIGN KEY (document_id, parent_seq)
    REFERENCES blocks (document_id, seq) ON DELETE CASCADE;
-- The index keeps those cascades from scanning the whole table.
CREATE INDEX ON blocks (document_id, parent_seq);

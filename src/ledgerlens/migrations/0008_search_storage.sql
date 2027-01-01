-- Search compares the question with every passage (search.py), so the approximate index was never
-- used: it only cost space and time on every insert.
DROP INDEX passages_embedding_idx;

-- Keep the vector in the row. Out of it, each comparison had to fetch it from a second table.
-- Rewritten in the order of the documents, so the passages of a company are close together.
ALTER TABLE passages ALTER COLUMN embedding SET STORAGE PLAIN;
CLUSTER passages USING passages_block_id_seq_key;

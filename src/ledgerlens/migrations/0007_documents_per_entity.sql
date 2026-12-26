-- A filing listed under two watched companies is stored for each of them. The original file
-- is still stored once: it is addressed by its sha256.
ALTER TABLE documents DROP CONSTRAINT documents_source_source_doc_id_key;
ALTER TABLE documents ADD UNIQUE (entity_id, source, source_doc_id);

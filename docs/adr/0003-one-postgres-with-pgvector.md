# One Postgres with pgvector instead of a separate vector database

Structured figures and embedded passages live in separate tables of one Postgres, linked to their source block by a real foreign key on block ID. A dedicated vector database was the original plan, but it would add a second system to keep in sync and links nothing enforces.

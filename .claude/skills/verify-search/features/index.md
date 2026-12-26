# Index

A user turns parsed documents into searchable passages. The first `index` handles every parsed document, newest first; a second run does nothing; a document whose blocks were rewritten (or a new document) is indexed again and nothing else is touched. Form 4 row tables and tiny fragments get no passage.

## Sub-features

- `idx-first` makes passages for every parsed document and prints the counts.
- `idx-rerun` does nothing the second time.
- `idx-skips` leaves out Form 4 row tables and fragments, and keeps each passage an exact part of its block.
- `idx-reread` indexes again only the document that `process --redo` re-read, with new passage rows.
- `idx-limit` honours `--limit` (checked on the re-read).

## How to get to it (user POV)

- `python -m ledgerlens index [--limit N]` after `process`.
- Read `passages` (`block_id`, `seq`, `text`, `context`, `embedding_model`) and `documents.indexed_at` with SQL.

## Driving it with ll

Preconditions:

- Launch, `seed-corpus` and `process` done, `ll doctor` passes, and `ll sql --feature index --step before "SELECT count(*) FROM passages"` gives `0`.

- **First run.** Run `ll run --feature index --step first --expect-exit 0 --expect "8 documents, 18 passages, 8 skipped, 18 embedded" -- index`. Output `8 documents, P passages, S skipped, E embedded` with P above 0 and E at most P (the reference run gives `8 documents, 18 passages, 8 skipped, 18 embedded`; the numbers can move if the model or the splitting changes, the relations cannot). Run `ll sql --feature index --step marked "SELECT count(*) AS documents, count(indexed_at) AS indexed FROM documents WHERE status = 'parsed'"`: `8 | 8`.
- **Re-run.** Run `ll run --feature index --step rerun --expect-exit 0 --expect "0 documents, 0 passages, 0 skipped, 0 embedded" -- index`. Run `ll sql --feature index --step total "SELECT count(*), max(id) FROM passages"`: the same count as `P` from the first run, and no new passage ids (the same `max`) as before the re-run (read it before and after: run the query as `total-before` right before the re-run, `total-after` right after).
- **Exact parts, nothing skipped by mistake.** Run `ll sql --feature index --step exact "SELECT count(*) AS passages, count(*) FILTER (WHERE position(p.text IN b.text) > 0) AS exact_parts, count(*) FILTER (WHERE p.embedding_model = 'BAAI/bge-small-en-v1.5') AS model_ok, count(*) FILTER (WHERE p.context <> '') AS with_context FROM passages p JOIN blocks b ON b.id = p.block_id"`: all four numbers equal. Run `ll sql --feature index --step form4 "SELECT d.doc_type, b.kind, count(*) FROM passages p JOIN blocks b ON b.id = p.block_id JOIN documents d ON d.id = b.document_id WHERE d.doc_type IN ('4', '4/A') GROUP BY 1, 2"`: only `paragraph` rows (footnotes and remarks), no `table`. Run `ll sql --feature index --step context "SELECT p.context FROM passages p JOIN blocks b ON b.id = p.block_id JOIN documents d ON d.id = b.document_id WHERE d.id = 1 ORDER BY p.id LIMIT 2"`: a line such as `Northwind Widgets Inc, 10-K, period ended 2024-12-31. Item 1. Business`.
- **A re-read document is indexed again.** Record `ll sql --feature index --step redo-before "SELECT d.id, d.indexed_at, (SELECT count(*) FROM passages p JOIN blocks b ON b.id = p.block_id WHERE b.document_id = d.id) AS passages, (SELECT min(p.id) FROM passages p JOIN blocks b ON b.id = p.block_id WHERE b.document_id = d.id) AS first_passage FROM documents d ORDER BY d.id"`. Run `ll run --feature index --step redo -- process --redo --limit 1` (the oldest published document, id `1`; exit 0, `1 documents, ...`). Run `ll sql --feature index --step marked-null "SELECT id, indexed_at IS NULL AS needs_index FROM documents ORDER BY id"`: only document `1` is `True`. Run `ll run --feature index --step reindex --expect-exit 0 --expect "1 documents, 7 passages" -- index --limit 5`, then the `redo-before` query again as `redo-after`: document `1` has the same number of passages, a higher `first_passage` (new rows) and a newer `indexed_at`; every other row is identical to the `redo-before` result (the other documents were not touched). Do not add documents between `index.md` and `search.md`: `search.md` ends with the one step that does (`s-new-text`).
- **Limit.** Make two documents pending: `ll run --feature index --step redo2 -- process --redo --limit 2` (the two oldest published, documents `1` and `3`; `2 documents, ...`). `ll sql --feature index --step pending "SELECT id FROM documents WHERE indexed_at IS NULL ORDER BY id"`: `1`, `3`. Run `ll run --feature index --step limit1 --expect-exit 0 --expect "1 documents" -- index --limit 1`: one document (the newest of the pending, `3`: `1 documents, 5 passages, 1 skipped, 5 embedded`). The `pending` query again (`pending-one`): only `1`. Run `ll run --feature index --step rest --expect "1 documents" -- index`, and the query once more: nothing pending.
- **Proof.** The `index/` evidence shows the first run, the zero re-run, the exactness query, and the re-read run touching one document.

## Gotchas

- Counts depend on the splitting and the model; assert relations (re-run zero, exact parts equal passages), not the reference numbers. If `idx-first` shows `0 documents`, the documents were not `parsed`: run `process` first.
- Real SEC filings never change after publication: the only way a stored document is "changed" is that `process --redo` rewrote its blocks (after a reader improvement), which is what `idx-reread` drives. A new document (`search.md`, `s-new-text`) is indexed on its own. Both leave `indexed_at` alone for every other document.
- `--redo --limit 1` takes the oldest published document, which is document `1` in this corpus.
- `ll corrupt` and `ll tamper` are used by `search.md`; restore before the next step.
- Covered by pytest only, not run here: splitting of blocks over the model's 512-token limit at sentence or row boundaries, the embedding cache, parallel runs with SKIP LOCKED (`tests/test_passages.py`).

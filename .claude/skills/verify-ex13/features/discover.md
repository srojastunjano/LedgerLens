# Discover the EX-13 with its 10-K

A user watches a company whose financial statements are in the EX-13. `discover` queues that exhibit together with the annual report, and running it again queues nothing new.

## Sub-features

- `ex13-queued` queues the `EX-13` as its own document with the `filing_ref` and publication time of its `10-K`.
- `ex13-idempotent` queues nothing on a second `discover`.
- `ex13-downloaded` downloads both originals (with the rest of the queue).

## How to get to it (user POV)

- `python -m ledgerlens watch add IBM`, `discover`, `download`.
- Read the queue with SQL on `documents`.

## Driving it with ll

Preconditions: launch and doctor done, all tables at 0 rows.

- **Queue.** `ll run --feature discover --step add -- watch add IBM --years 1`, then `ll run --feature discover --step discover -- discover`: exit `0`, `queued N new documents` (120 in the reference run).
- **The pair.** `ll sql --feature discover --step pair "SELECT e.id AS ex13, e.doc_type, e.status, m.id AS annual, m.doc_type, m.status, e.filing_ref, e.published_at = m.published_at AS same_time, e.url FROM documents e LEFT JOIN documents m ON m.filing_ref = e.filing_ref AND m.doc_type LIKE '10-K%' WHERE e.doc_type LIKE 'EX-13%'"`: one row per annual report in the window, `annual` not empty, both `queued`, `same_time` `True`, and the `url` is a `.htm` file of the same accession folder.
- **Idempotent.** `ll run --feature discover --step discover-again --expect-exit 0 --expect "queued 0 new documents" -- discover`, then `ll sql --feature discover --step no-duplicates "SELECT count(*) AS docs, count(DISTINCT (source, source_doc_id)) AS files, count(*) FILTER (WHERE doc_type LIKE 'EX-13%') AS ex13, count(*) FILTER (WHERE doc_type LIKE '10-K%') AS annual FROM documents"`: `docs` = `files` = N, `ex13` = `annual`.
- **Download.** `ll run --feature setup --step download --expect-exit 0 -- download` (N requests, under a minute in the reference run), `ll sql --feature setup --step status "SELECT status, count(*) FROM documents GROUP BY 1"`: only `downloaded | N`, and `ll check-raw --feature setup --step raw`: `PASS`.

## Gotchas

- N depends on the date: assert relations. With `--years 1` there is normally one 10-K in the window; around its filing anniversary there can be none or two. With none the journey is unreachable: add with `--years 2` in a fresh run and say so.
- `discover` skips filings it already knows (by accession number). A database that queued a 10-K before EX-13 support therefore never gets that filing's EX-13 by running `discover` again. This recipe starts empty and does not exercise that upgrade.
- If `ll run` says `another ledgerlens command of a verify run is running`, another run holds the lock: wait and repeat the same step.

# Discover

A user asks LedgerLens to look at the SEC's filing lists for every active watched company and queue the files it has not seen: annual and quarterly reports, current reports with their exhibits, proxy statements, insider forms and offering documents, within the years chosen when adding. Running it again queues nothing new.

## Sub-features

- `disc-skip-inactive` does not look at removed companies.
- `disc-queue` queues each file of each filing as one `documents` row with status `queued`.
- `disc-types` queues only the default document types, 8-K exhibits (`EX-99*`) with their 8-K, the `EX-13*` of an annual report with its 10-K, and the raw XML of Form 4.
- `disc-window` keeps to the years chosen at `watch add`.
- `disc-idempotent` queues nothing on a re-run.
- `disc-nothing-downloaded` stores no original and changes no status.
- `disc-remove-keeps` keeps queued documents when the company is removed.

## How to get to it (user POV)

- `python -m ledgerlens discover`, after `watch add`.
- Read the queue with SQL on `documents`.

## Driving it with ll

Preconditions:

- `ll launch --skill verify-discovery` done (or the database emptied by cleanup and a new launch if you ran `watchlist.md` before), `ll doctor` passes, all tables at 0 rows.

- **Skip inactive.** Run `ll run --feature discover --step add -- watch add SPCX --years 1` then `ll run --feature discover --step remove -- watch remove SPCX`. Run `ll run --feature discover --step discover-inactive -- discover`. Exit `0`, stdout `queued 0 new documents`. Run `ll sql --feature discover --step none "SELECT count(*) FROM documents"`: `0`. With no documents at all, the zero proves the removed company was skipped, not that its files were already queued.
- **Queue.** Run `ll run --feature discover --step readd -- watch add SPCX` (reactivate, keeps `1y`), then `ll run --feature discover --step discover -- discover`. Exit `0`, stdout `queued N new documents` with N greater than 0 (about 28). Run `ll sql --feature discover --step queued "SELECT doc_type, status, count(*) FROM documents GROUP BY 1, 2 ORDER BY 3 DESC"`: every row has status `queued`; `10-Q`, `4` and `8-K` appear, plus at least one `EX-99.*` row; the counts add up to N.
- **Row content.** Run `ll sql --feature discover --step row-shape "SELECT count(*) AS docs, count(*) FILTER (WHERE source = 'edgar' AND attempts = 0 AND sha256 IS NULL AND storage_path IS NULL AND fetched_at IS NULL) AS untouched, count(*) FILTER (WHERE url LIKE 'https://www.sec.gov/Archives/edgar/data/%') AS sec_urls FROM documents"`: the three numbers are equal.
- **Types.** Run `ll sql --feature discover --step types "SELECT DISTINCT doc_type FROM documents ORDER BY 1"`: every value is one of `10-K 10-K/A 10-Q 10-Q/A 8-K 8-K/A DEF 14A 4 4/A S-1 424B4` or starts with `EX-99` or `EX-13`. Run `ll sql --feature discover --step exhibits "SELECT count(*) AS orphan_exhibits FROM documents x WHERE x.doc_type LIKE 'EX-99%' AND NOT EXISTS (SELECT 1 FROM documents m WHERE m.filing_ref = x.filing_ref AND m.doc_type IN ('8-K', '8-K/A'))"`: `0`. Run `ll sql --feature discover --step form4-url "SELECT count(*) AS rendered_paths FROM documents WHERE doc_type IN ('4', '4/A') AND url LIKE '%/xsl%'"`: `0` (the raw XML is queued, not the rendered page).
- **Window.** Run `ll sql --feature discover --step window "SELECT min(published_at)::date AS oldest, current_date - interval '1 year' AS cutoff FROM documents"`. `oldest` is on or after `cutoff` minus a day (SPCX may have no older filings; then oldest is simply recent).
- **Nothing downloaded.** Run `ll check-raw --feature discover --step raw`: `0 documents with an original, 0 distinct files, 0 files in RAW_DIR`, `PASS`.
- **Idempotent.** Run `ll run --feature discover --step discover-again -- discover`. Exit `0`, stdout `queued 0 new documents`. Run `ll sql --feature discover --step no-duplicates "SELECT count(*) AS docs, count(DISTINCT (source, source_doc_id)) AS distinct_files FROM documents"`: equal, and equal to N.
- **Remove keeps the queue.** Run `ll run --feature discover --step remove-again -- watch remove SPCX`, `ll run --feature discover --step discover-after-remove -- discover` (exit `0`, `queued 0 new documents`), then `ll sql --feature discover --step still-queued "SELECT status, count(*) FROM documents GROUP BY 1"`: `queued | N`.
- **Proof.** The `discover/` evidence folder shows the commands, exit codes and every query above.

## Gotchas

- N depends on the date and on what the company has filed: assert relations (re-run gives 0, queue equals N), not exact numbers.
- A company added with `--years 0` queues nothing meaningful (cutoff is today); use `--years 1` or more.
- `discover` reads the SEC's filing lists and one index page per 8-K and annual report, so it is slower than it looks (a few seconds); it never downloads the files themselves.
- `watch add` and `discover` print a `WARNING ...` line on stderr, without changing the exit code, when the company has filings of types that are not collected (20-F, 40-F, 6-K): none for SPCX, so this is not driven here (`tests/test_edgar_finder.py`, `tests/test_watchlist.py`).
- A first `discover` after removing and re-adding must not be used as proof of idempotence: only the second consecutive run is.
- Cannot be produced honestly with the real CLI and the real SEC, covered by pytest: one company failing without stopping the others and exit code `1` (`tests/test_watchlist.py::test_one_failing_company_does_not_stop_the_others`, `::test_cli_exits_non_zero_when_a_company_failed`), a filing never queued in part (`::test_a_filing_is_never_queued_half`), a per-company `doc_types` override (`::test_doc_types_override_is_used`; the CLI has no way to set it), and the finder's handling of older submission pages (`tests/test_edgar_finder.py`).

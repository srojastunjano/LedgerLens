# Download

A user fetches the files that discover queued. Each original is kept byte for byte, its sha256 and fetch details are recorded, the newest documents come first, `--limit` caps how many are tried, and running it again fetches nothing.

## Sub-features

- `dl-limit` tries at most N documents.
- `dl-newest-first` takes the most recently published queued documents first.
- `dl-fields` records status, hash, relative path, content type and fetch time.
- `dl-all` fetches the rest and a clean run exits 0.
- `dl-rerun` fetches nothing when nothing is queued.
- `dl-retry` queues failed downloads again first (`--retry-failed`); with nothing failed it queues none.

## How to get to it (user POV)

- `python -m ledgerlens download [--limit N] [--retry-failed | --repair]` after `discover` (`--repair` is in `raw-storage.md`).
- Read the result in `documents` and in the `RAW_DIR` folder.

## Driving it with ll

Preconditions:

- `ll launch --skill verify-download` done, the setup steps (`watch add SPCX --years 1`, `discover`) done, and `ll doctor` passes.
- `ll sql --feature download --step before "SELECT status, count(*) FROM documents GROUP BY 1"` shows only `queued | N` with N at least 4.

- **Limit.** Run `ll run --feature download --step limit3 -- download --limit 3`. Exit `0`, stdout `downloaded 3 documents`. Run `ll sql --feature download --step after-limit "SELECT status, count(*) FROM documents GROUP BY 1 ORDER BY 1"`: `downloaded | 3` and `queued | N-3`.
- **Newest first.** Run `ll sql --feature download --step newest-first "SELECT (SELECT max(published_at) FROM documents WHERE status = 'queued') < (SELECT min(published_at) FROM documents WHERE status = 'downloaded') AS queued_are_all_older"`: `True`. (Several files of one filing share a publish time: if the answer is `False` only because of equal times, compare with `<=` and note it.)
- **Fields.** Run `ll sql --feature download --step fields "SELECT id, doc_type, status, left(sha256, 12) AS sha, storage_path, content_type, fetched_at IS NOT NULL AS fetched, attempts, last_error FROM documents WHERE status = 'downloaded' ORDER BY id"`. Three rows; `status downloaded`, 64-hex sha (shown cut), `storage_path` like `ab/ab12....htm` (or `.xml` for a Form 4) starting with the first two hex digits of the sha, a content type such as `text/html` or `text/xml`, `fetched` true, `attempts 0`, empty `last_error`. Run `ll check-raw --feature download --step raw-after-limit`: `3 documents with an original, 3 distinct files, 3 files in RAW_DIR`, `PASS`.
- **The rest.** Run `ll run --feature download --step rest -- download`. Exit `0`, stdout `downloaded N-3 documents` (about 25 requests, a few seconds). Run `ll sql --feature download --step all-downloaded "SELECT status, count(*) FROM documents GROUP BY 1"`: only `downloaded | N`.
- **Re-run.** Run `ll run --feature download --step rerun -- download`. Exit `0`, stdout `downloaded 0 documents`. Run `ll check-raw --feature download --step raw-after-all`: `PASS`, N documents (distinct files N, or fewer if identical bytes were shared).
- **Retry flag.** Run `ll run --feature download --step retry-none -- download --retry-failed`. Exit `0`, stdout `queued 0 failed downloads again` then `downloaded 0 documents` (no download failed in this journey; documents that failed in `process` are never touched by it).
- **Proof.** The `download/` evidence shows: `3`, then `N-3`, then `0` fetched, the rows, and a passing `check-raw`.

## Gotchas

- Numbers depend on the date and the company: assert relations (3, then the rest, then 0), not exact N.
- `--limit` counts documents tried, failures included.
- Order is newest first, so `--limit 3` often gets Form 4 files, not the 10-Q. That is correct behavior.
- If SEC blocks (`STOP: SEC is blocking`), the run stops, that document waits at least 10 minutes and the attempt is not counted. Wait, do not retry in a loop.
- `--retry-failed` and `--repair` exclude each other (`error: argument --repair: not allowed with argument --retry-failed`, exit `2`). A failed download needs the SEC to answer 404 or to give up after 5 attempts, which cannot be produced on demand, so `--retry-failed` is only driven with nothing to retry (its queueing of failed documents: `tests/test_downloader.py`).
- Cannot be produced honestly with the real CLI and the real SEC, covered by pytest, not run here: transient failure with backoff (5, 10, 20, 40 minutes) and giving up after 5 attempts (`tests/test_downloader.py::test_transient_failure_backs_off_then_succeeds`, `::test_gives_up_after_max_attempts`), 404/410 failing at once (`::test_permanent_error_fails_at_once`), 403/429 and block pages stopping the run (`::test_blocking_status_stops_the_run`, `::test_block_page_is_not_stored_and_stops_the_run`), empty bodies (`::test_empty_body_is_a_failure_and_nothing_is_stored`), parallel runs with SKIP LOCKED (`::test_skip_locked_two_connections`) and the exit code `1` with `FAILED` lines.

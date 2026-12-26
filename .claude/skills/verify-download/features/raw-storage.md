# Raw storage

A user can trust that the original of every downloaded document is on disk exactly as fetched: under `RAW_DIR` in a folder named by the first two hex digits of its sha256, named by the sha256 plus the file extension, with the database holding the same hash and the relative path. A file that no longer matches its hash is detectable.

## Sub-features

- `raw-layout` stores `<2 hex>/<sha256><ext>`, no stray or partial files.
- `raw-hash` recomputes the hash of the file on disk and gets the recorded one.
- `raw-shared` lets identical bytes share one file.
- `raw-damaged` shows that a file changed on disk no longer matches, and that a plain `download` does not hide or repair it.
- `raw-repair` fetches a damaged or a missing original again with `download --repair`, restoring the same bytes, and refuses to run when most originals are missing.
- `raw-isolated` leaves the real `data/raw` untouched.

## How to get to it (user POV)

- Open the files under `RAW_DIR` and read `documents.sha256` and `documents.storage_path`.
- Re-run `python -m ledgerlens download` and `python -m ledgerlens download --repair`.

## Driving it with ll

Preconditions:

- `features/download.md` has been driven on this run: all N documents are `downloaded`.

- **Layout.** Run `ll check-raw --feature raw-storage --step layout`. Last line `PASS`; it checks each document's file exists at `storage_path`, sits in the folder named by the sha's first two characters, starts with the sha, hashes to the sha, and that no file in `RAW_DIR` is unreferenced (this also rules out leftover `.part-*` files).
- **Independent hash.** Pick a document: `ll sql --feature raw-storage --step pick "SELECT id, storage_path, sha256 FROM documents ORDER BY id LIMIT 1"`. Compute the hash with a tool that is not the helper: `shasum -a 256 data/verify-scratch/<run id>/raw/<storage_path>`. The printed hash equals the `sha256` column (run id is in `ll launch` output and `run.json`).
- **Extension.** Run `ll sql --feature raw-storage --step extensions "SELECT split_part(storage_path, '.', 2) AS ext, count(*) AS docs, count(*) FILTER (WHERE lower(url) LIKE '%.' || split_part(storage_path, '.', 2)) AS url_has_same_ext FROM documents GROUP BY 1 ORDER BY 2 DESC"`: extensions such as `htm` and `xml`, and `docs` equals `url_has_same_ext` on every row.
- **Shared bytes.** Run `ll sql --feature raw-storage --step sharing "SELECT count(*) AS documents, count(DISTINCT storage_path) AS files FROM documents"`. If `documents` is greater than `files`, identical bytes were stored once (the SEC served the same bytes under two URLs). If they are equal this sub-feature was not exercised by this company: report it as not exercised (pytest: `tests/test_downloader.py::test_identical_content_shares_one_file`); do not force it.
- **Damage.** Take the id from the `pick` step. Run `ll tamper <id> --feature raw-storage --step tamper`: `tampered; file does not match its stored sha256`. Run `ll check-raw --feature raw-storage --step raw-damaged`: exit `1`, a line `document <id>: <path> missing or not matching sha256 ...`, last line `FAIL`. Run `ll run --feature raw-storage --step rerun-damaged -- download`: exit `0`, `downloaded 0 documents` (a downloaded document is not fetched again, so a plain `download` does not repair the damage; processing refuses such a file, see `verify-processing`). Run `ll run --feature raw-storage --step repair -- download --repair`: exit `0`, stdout `checked N originals, restored 1` (the whole directory was checked; the damaged file was fetched again and, the SEC serving the same bytes, written back). Run `ll check-raw --feature raw-storage --step raw-repaired`: `PASS`. Run `repair` again as `repair-again`: `checked N originals, restored 0`.
- **Missing file.** Move the file of the `pick` document out of `RAW_DIR`: `mkdir -p data/verify-scratch/<run id>/away/<first two hex>` and `mv data/verify-scratch/<run id>/raw/<storage_path> data/verify-scratch/<run id>/away/<storage_path>`. Run `ll check-raw --feature raw-storage --step raw-missing`: exit `1`, `document <id>: <path> missing or not matching sha256 ...`, `FAIL`. Run `ll run --feature raw-storage --step repair-missing -- download --repair`: exit `0`, `checked N originals, restored 1`; `ll check-raw --feature raw-storage --step raw-after-missing`: `PASS`. Remove the empty `away` folder.
- **Wrong `RAW_DIR` is refused.** Move more than half of the first-level folders of `data/verify-scratch/<run id>/raw/` into `data/verify-scratch/<run id>/away/` (for example `for d in $(ls data/verify-scratch/<run id>/raw | head -16); do mv data/verify-scratch/<run id>/raw/$d data/verify-scratch/<run id>/away/; done` for 28 documents). Run `ll run --feature raw-storage --step repair-wrong-dir -- download --repair`: exit `2`, stderr `error: 16 of 28 originals are missing from <RAW_DIR>: is RAW_DIR right? Nothing was downloaded.` (it stopped without a single request). Move the folders back and run `ll check-raw --feature raw-storage --step raw-final`: `PASS`. In this journey `--retry-failed` has nothing to queue: `ll run --feature raw-storage --step retry-none -- download --retry-failed` prints `queued 0 failed downloads again` then `downloaded 0 documents` (a combination with `--repair` is a usage error, exit `2`: `not allowed with argument --retry-failed`).
- **Isolation.** `ll cleanup` ends with `real data unchanged: YES (... data/raw listing)`: the real `data/raw` listing is identical before and after.
- **Proof.** The `raw-storage/` evidence folder holds the verdicts, the hashes and the restore.

## Gotchas

- `ll tamper` only appends a marker to a scratch file and removes it again on `--restore`; it refuses files that are not tampered. `download --repair` is the user-facing way back and costs one SEC request per damaged or missing file; a file moved into `RAW_DIR` under another name would be reported by `check-raw` as unreferenced.
- `check-raw` counts every file under `RAW_DIR`: do not put anything else there.
- The helper recomputes hashes itself, so the independent `shasum` step is what proves the helper is not agreeing with itself.
- The original is compared with its own recorded hash, not with a fresh download from the SEC; byte-identity with the SEC's copy is not verified here (that would cost extra requests).
- Cannot be produced honestly with the real CLI and the real SEC: a damaged file replaced by a later fetch of a still-queued document (`tests/test_downloader.py::test_damaged_existing_file_is_replaced`), a disk error during storing (`::test_local_error_raises_without_using_an_attempt`), and the SEC now serving different bytes for a stored hash (`FAILED document <id>: SEC now serves different bytes ...; the original was not replaced`, covered by the `repair` tests in `tests/test_downloader.py`).

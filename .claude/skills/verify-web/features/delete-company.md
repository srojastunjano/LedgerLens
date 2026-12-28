# Delete a company

A person presses `Delete` on a row. A dialog names the company and says how many documents go. `Cancel` or Escape closes it and changes nothing. `Delete` in the dialog removes the company, its documents, blocks, figures, insider trades and searchable text, deletes its original files, hands the disk space back and keeps every other company exactly as it was. The company can be added again afterwards and loads in full.

## Sub-features

- `del-dialog` the dialog is titled `Delete <name>?` and says `its <n> documents`, with `n` equal to the row's count.
- `del-cancel` `Cancel` closes the dialog; the company is still listed; no DELETE request was sent; database and `RAW_DIR` unchanged.
- `del-escape` Escape does the same.
- `del-confirm` `Delete` shows `Deleted <name>. Its disk space is free again.`, removes the row, and clears the panel of an earlier finished update, also on the server.
- `del-only-that` no row of the deleted company is left in any table, every table lost exactly its rows, and the other company's rows, originals and hashes are unchanged.
- `del-files` the company's original files are gone from `RAW_DIR` and nothing else was removed.
- `del-space` the database is smaller after the delete.
- `del-again` deleting it a second time through the API answers 404.
- `del-readd` adding the company again loads it fully, as a new entity.
- `del-controls` the delete checks themselves can fail (negative control).

## How to get to it (user POV)

- On `http://127.0.0.1:8082`, choose the `Delete` button in the company's row. The button's accessible name is `Delete <company name>`.
- In the dialog `Delete <name>?`, choose `Cancel` (it has the focus when the dialog opens), press Escape, or choose `Delete`.

## Driving it with web_check

Preconditions:

- SKILL.md Launch done, both doctors pass, and `wb --run <id> journey add` passed on this run (ANT stored with documents).
- No live update lock, no update running. The journey adds SPCX through the page if it is missing (about 28 documents, a few minutes, real SEC) so there is a second company to protect.

- **Open the dialog.** Run `wb --run <id> journey delete`. The journey presses `Delete Anthropic, PBC`: `PASS  the dialog names the company` (heading `Delete Anthropic, PBC?`), `PASS  the dialog says how many documents go` (the text contains `its <n> documents`, `n` read from the database). Evidence `delete/02-dialog`.
- **Cancel and Escape.** It closes the dialog with `Cancel`, then reopens it and presses Escape. For each: `PASS  Cancel: the dialog closes`, `PASS  Cancel: the company is still listed`, `PASS  Cancel: the database and RAW_DIR are unchanged`, `PASS  Cancel: no DELETE request was sent`, `PASS  Cancel: the page is usable again`, and the same five for `Escape`. The first four read the tables' row counts and the file list of `RAW_DIR` before and after.
- **Confirm.** It opens the dialog and presses `Delete`: `PASS  the page says the company was deleted and the disk space is free again` (status line `Deleted Anthropic, PBC. Its disk space is free again.`), `PASS  the row is gone`, `PASS  the Finished panel of the earlier update is gone`, `PASS  the server forgot the earlier update, so a reload agrees` (`/api/status` shows `running: false`, no exit code, no lines), `PASS  SPCX is still listed`.
- **What went and what stayed.** Six checks from the run database and `RAW_DIR`: `no row of the deleted company is left in any table`; `its original files are gone from RAW_DIR  [<n> of <n> gone]`; `every table lost exactly the deleted company's rows`; `the other company's rows are unchanged in every table`; `the other company's originals are still there with the right hashes`; `RAW_DIR lost only the deleted company's originals`. Then `PASS  the database is smaller after the delete (the space was given back)  [before <bytes> bytes, after <bytes> bytes]`.
- **Again, and back.** `PASS  deleting it again through the API answers 404  [404 {'error': 'That company is not in the database'}]`. The journey then adds ANT again through the page: `PASS  re-added ANT loads fully (all documents parsed and indexed, passages exist)` with a new entity id, `PASS  originals on disk match the database (ll check-raw)` and `PASS  the row is back`.
- **Negative control.** Run `wb --run <id> control` after the journeys (it needs two companies with documents). It runs the same six checks on wrong states: (1) nothing deleted: `PASS  the checks FAIL when nothing was deleted (rows and files still there)  [4 of 6 checks failed]`; (2) the first company's rows deleted with the app's own function but its originals left: `PASS  the file check FAILS on a leftover original while the row checks PASS`, then with the originals removed `PASS  with the originals also gone, every check PASSES (the checks are not always red)  [6 of 6]`; (3) one block of the other company removed: `PASS  the 'other company unchanged' checks FAIL when a bystander's row is lost`. Exit 0 and no `FAIL` line. The deleted state is made in the run database only (marked SCAFFOLDING in the output).
- **Proof.** `data/verify-evidence/<id>/web/delete/`: `01-before` (page, row counts, database size), `02-dialog`, `03-deleted`, `04-raw-after-readd`, `05-re-added`, `06-result.txt`; `web/control/01-negative-control.txt`.

## Gotchas

- Delete is refused while an update runs (HTTP 409, `An update is running. Wait for it to finish, then delete the company.`) and the button is disabled; the `delete` journey waits for its adds to end first. That refusal is proven in [progress-and-failures.md](./progress-and-failures.md).
- The journey expects the message `Deleted <name>. Its disk space is free again.`. If the database is busy the page says `The database was in use, so it keeps the space and reuses it for new filings.` instead and the check fails; that is the app's fallback, not necessarily a broken delete: report the failed check with the message shown. The fallback itself is produced on purpose by `journey failures` (e), see [progress-and-failures.md](./progress-and-failures.md).
- After Cancel and Escape the journey waits half a second before it looks: a delete the page should not have sent is otherwise still on its way, and only the disabled button showed it.
- `control` destroys data of the run: after it, run nothing else on this run except Stop and Cleanup.
- The `database is smaller` check compares `pg_database_size` before and after the delete.
- The app keeps an original that another company also uses (`watchlist.delete_company`; `tests/test_web.py::test_delete_removes_everything_of_that_company_only` covers it). The journey's two companies share no file, so it does not exercise that case.
- Re-adding makes a new entity id; do not compare ids across the delete.

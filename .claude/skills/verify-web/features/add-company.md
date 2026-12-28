# Add a company

A person types a ticker symbol, picks the stock exchange and presses `Add company`. The page checks with the SEC that the ticker is listed there, stores the company, says `Added <name>.` and starts an update that loads its filings. When the update ends the row shows how many documents were stored. Adding the same company again changes nothing, a company that was removed from the watchlist comes back with its data, and a company that files forms the program does not collect is added with a visible note.

## Sub-features

- `add-store` adds a company from a lowercase ticker; it is stored and the page says `Added <name>.`.
- `add-finished` ends the update with the heading `Finished` and exit code 0, and the row shows ticker, name, documents, `0` still loading and the newest filing date, equal to the database.
- `add-loaded` every document of the company is parsed and indexed, none failed, blocks and passages exist, and every original is on disk under its sha256.
- `add-reload` reloading the page shows the same row.
- `add-again` adding the same ticker again makes no second entity, identifier, watchlist row or document.
- `add-reactivate` a company removed from the watchlist shows `(no longer updated)` with its documents intact, and adding it again makes it active with the same documents, blocks and rows.
- `add-foreign` a company whose filings include 20-F or 6-K forms is added with a second line `Note: <n> filings skipped (...): these forms are not collected.`.

## How to get to it (user POV)

- Open `http://127.0.0.1:8082`. Type the ticker in `Ticker symbol`, choose the exchange in `Stock exchange` (`NYSE`, `Nasdaq`, `CBOE`, `TXSE`, `OTC`; `LSE (not available yet)` is disabled), press `Add company` or Enter.
- Removing a company from the watchlist is done in the terminal (`python -m ledgerlens watch remove <ticker>`); the page only shows the result and lets the person add it again.

## Driving it with web_check

Preconditions:

- SKILL.md Launch done and both doctors pass.
- `add`: ANT (the SEC's ticker for Anthropic, PBC, on Nasdaq) is not in the run database and no update runs. `inactive`: SPCX is in the run database with documents, so `delete` was run first. `foreign`: AZN is not in the run database and the SEC lists it on an exchange the page offers (the journey asks the SEC and uses the first of `NYSE`, `Nasdaq`, `CBOE`, `TXSE`, `OTC` that matches).

- **Add and follow it.** Run `wb --run <id> journey add`. The journey opens the page, types `ant` (lowercase), chooses `Nasdaq` and presses `Add company`. `PASS  ANT is stored in the run database  [Anthropic, PBC]`, the status line reads `Added Anthropic, PBC.`, and the heading `Finished` appears (progress is in [progress-and-failures.md](./progress-and-failures.md)). `PASS  the update's exit code is 0`.
- **The row equals the database.** `PASS  the row shows ticker, name, documents (= database count), 0 still loading and the newest filing date  [page ['ANT', 'Anthropic, PBC', '<n>', '0', '<date>', 'Delete'], database [...]]`; `PASS  every document is parsed and indexed, none failed  [<n> loaded of <n>, 0 failed]`; `PASS  blocks and passages exist`; `PASS  originals on disk match the database (ll check-raw)  [<n> documents with an original, <n> distinct files, <n> files in RAW_DIR]`. The journey's own `INFO` lines carry the progress lines and the counts.
- **Reload.** `PASS  after reloading, the same row is shown`.
- **Add again.** The journey submits `ANT` / `Nasdaq` a second time: `PASS  adding ANT again: the page says Added again`, `PASS  adding ANT again: its update ran and ended with 0`, `PASS  adding ANT again made no second entity, identifier or watchlist row`, `PASS  adding ANT again added no document and removed none`. Ends `RESULT: <n> PASS, 0 FAIL`.
- **Removed, then added again.** Run `wb --run <id> journey inactive` after `delete`. The journey runs `watch remove SPCX` through the helper (`ll run`, evidence step `watch-remove`, output `stopped watching ...`), reloads: `PASS  the row says (no longer updated)` (the Company cell reads `<name> (no longer updated)`) and `PASS  its documents are all still there`. It then adds SPCX again through the page: `PASS  the row is active again`, `PASS  its data is intact (same documents, blocks and rows)`, `PASS  it is active in the watchlist and there is still one entity`, and `check-raw` passes.
- **Foreign filer.** Run `wb --run <id> journey foreign`. After `Add company` the status line has two lines: `Added <name>.` and `Note: <n> filings skipped (<counts by form>): these forms are not collected.` The journey prints it as an `INFO  message:` line. The update ends with 0, the row `AZN` is listed and `PASS  whatever was collected for AZN is loaded`.
- **Proof.** `data/verify-evidence/<id>/web/add/` has `01-before` (the page before the add), `02-running`, `03-finished`, `04-raw`, `05-reloaded`, `06-added-again`, `NN-result.txt`; `inactive/`, `foreign/` likewise. Each `.txt` has the ARIA snapshot and the database view, each `.png` the page.

## Gotchas

- The ticker `ANT` and the name `Anthropic, PBC` come from the SEC's list; the journey checks the name contains `Anthropic`. If the SEC changes either, `add` fails at `ANT is stored` or at the exchange check (`No SEC company has ticker ANT` or `SEC lists ANT on ..., not on Nasdaq`): report it, do not edit the journey to a different company.
- Document counts differ from day to day (the newest filing moves). The journey compares the page with the database, never with a fixed number.
- The update's own `Summary` lines (`New filings added`, `Total documents`, `Newest filing`) are read from the real database: they do not match the row. See SKILL.md.
- `foreign` depends on what the SEC lists for AZN that day; if it lists no exchange the page offers, the journey fails its precondition and nothing is added.
- `inactive` uses the CLI (`watch remove`) because the page has no way to remove a company from the watchlist; the delete button removes the company and its data for good.
- A row's button has the visible text `Delete` but the accessible name `Delete <company name>`; select it by that name, not by text.

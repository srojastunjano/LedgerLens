# Pipeline end to end

A user watches one company, finds its filings, downloads the originals, reads them into blocks, figures and insider trades, and can follow any stored figure or trade back to its exact place in the original file. This is the product's core promise (every record has a source trace) and the only feature file that crosses all stages. The other three skills go deeper on one stage each.

## Sub-features

- `pipe-watch` adds a company with a short history.
- `pipe-discover` queues its files and a re-run queues nothing.
- `pipe-download` stores the originals and a re-run fetches nothing.
- `pipe-process` reads them and a re-run reads nothing.
- `pipe-trace-figure` follows a stored figure to its element in the original file.
- `pipe-trace-trade` follows a stored insider trade to its row in the original Form 4.
- `pipe-current` shows that `current_figures` keeps one row per fact.

## How to get to it (user POV)

- `python -m ledgerlens watch add TICKER --years N`, then `discover`, `download`, `process`.
- Read the result with SQL on `documents`, `blocks`, `figures`, `insider_trades`, `quarantine` and the `current_figures` view, and open the original under `RAW_DIR`.

## Driving it with ll

Preconditions:

- `ll launch --skill verify-ledgerlens` printed `launched run <id> ... empty, migrated` and `ll doctor` passes.
- The database has no watchlist entries and no documents.

- **Watch.** Run `ll run --feature pipeline --step add -- watch add SPCX --years 1`. Exit code `0`, stdout `watching SPACE EXPLORATION TECHNOLOGIES CORP`. Then `ll run --feature pipeline --step list -- watch list` prints one line starting `SPCX` ending `1y`.
- **Discover.** Run `ll run --feature pipeline --step discover -- discover`. Exit `0`, stdout `queued N new documents` with N about 28 (it varies with the date). Run `ll sql --feature pipeline --step queued "SELECT doc_type, status, count(*) FROM documents GROUP BY 1,2 ORDER BY 3 DESC"`: every row is `queued`, and includes `10-Q` and `4`. Run `discover` again as step `discover-again`: `queued 0 new documents`.
- **Download.** Run `ll run --feature pipeline --step download -- download`. Exit `0`, stdout `downloaded N documents` with the same N. Run `ll check-raw --feature pipeline --step raw`: ends `PASS`, one file per distinct sha256. Run `download` again as `download-again`: `downloaded 0 documents`.
- **Process.** Run `ll run --feature pipeline --step process -- process`. Exit `0`, stdout `N documents, B blocks, F figures, T trades, Q quarantined` with N the same count, B and F above zero, T above zero (Form 4 files are in the history). Run `ll sql --feature pipeline --step parsed "SELECT status, count(*) FROM documents GROUP BY 1"`: only `parsed`. Run `process` again as `process-again`: `0 documents, 0 blocks, 0 figures, 0 trades, 0 quarantined`.
- **Trace a figure.** Run `ll trace figure --concept us-gaap:Assets --feature pipeline --step trace-figure`. Exit `0`, last line `RESULT: PASS`. The output shows the figure, its block (kind `fact`, an anchor like `#f-61`), the document (a `10-Q` with its sec.gov URL), the stored original path and sha256, the element found at the anchor (`<nonFraction>`), and `element shows 254,045 x 10^6 = 254045000000; figure value 254045000000` style agreement (scale and, for a loss, the minus sign are applied: the figure's value must equal the signed number).
- **Trace a trade.** Run `ll trace trade --feature pipeline --step trace-trade`. Exit `0`, `RESULT: PASS`: the anchor (a path like `/*[1]/*[8]/*[1]`) resolves to a `nonDerivativeTransaction` or similar element in the original Form 4 XML whose shares, price, shares after, transaction code, acquired/disposed code and date each equal the stored trade (a price the filing leaves blank must be empty in the database).
- **Current figures.** Run `ll sql --feature pipeline --step current "SELECT (SELECT count(*) FROM figures) AS figures, (SELECT count(*) FROM current_figures) AS current_figures, (SELECT count(*) FROM (SELECT DISTINCT entity_id, concept, unit, period_start, period_end, dimensions FROM figures) k) AS distinct_facts"`. `current_figures` equals `distinct_facts` and is at most `figures`.
- **Proof.** The evidence folder holds all of the above; `ll cleanup` then shows `real data unchanged: YES`.

## Gotchas

- Counts depend on the date and on what SPCX filed; assert relations (re-run gives 0, current equals distinct facts), not exact numbers.
- Newest-first download order means `--limit` takes the newest files, which may not include a 10-Q. This journey downloads everything, so it is safe.
- A `trace` PASS on a figure needs a fact block; the default pick filters to tagged (`xbrl`) figures of a 10-Q. If no 10-Q was queued, use `--doc-type 10-K` or report the precondition as unmet.
- If SEC blocks (`STOP: SEC is blocking`), later stages cannot run; report PARTIAL with the stage reached. The offline fallback in SKILL.md proves only process and trace.
- Covered by pytest only, not here: retry and backoff after transient errors, block pages, one company failing during discover (see the other skills' Gotchas).

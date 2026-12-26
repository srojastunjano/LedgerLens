# Watchlist

A user chooses which US companies to follow: adds them by ticker with a number of years of history, lists them, stops following them (their stored documents stay), re-adds them later, and is stopped at 25 active entries.

## Sub-features

- `wl-add` adds a company by ticker with `--years`.
- `wl-list` shows ticker, name, years and `(inactive)`.
- `wl-unknown` rejects a ticker the SEC does not have.
- `wl-remove` deactivates an entry; removing an unwatched ticker is an error.
- `wl-readd` reactivates a removed entry without creating a second one, and keeps its years unless `--years` is given.
- `wl-limit` refuses the 26th active entry and refuses reactivation over the limit.

## How to get to it (user POV)

- `python -m ledgerlens watch add TICKER [--years N]`
- `python -m ledgerlens watch list`
- `python -m ledgerlens watch remove TICKER`

## Driving it with ll

Preconditions:

- `ll launch --skill verify-discovery` done and `ll doctor` passes with all tables at 0 rows.
- Network access to sec.gov (each `watch add` fetches the ticker list once).

- **Add.** Run `ll run --feature watchlist --step add -- watch add SPCX --years 1`. Exit `0`, stdout `watching SPACE EXPLORATION TECHNOLOGIES CORP`. Run `ll run --feature watchlist --step list -- watch list`: exit `0`, one line `SPCX     SPACE EXPLORATION TECHNOLOGIES CORP  1y`. Run `ll sql --feature watchlist --step stored "SELECT e.name, e.kind, e.country, w.backfill_years, w.active, (SELECT string_agg(i.scheme, ',' ORDER BY i.scheme) FROM entity_identifiers i WHERE i.entity_id = e.id) AS identifiers FROM watchlist w JOIN entities e ON e.id = w.entity_id"`: one row, `company`, `US`, `1`, `True`, `cik,ticker`.
- **Unknown ticker.** Run `ll run --feature watchlist --step unknown -- watch add ZZZZNOPE`. Exit `2`, stderr `error: No SEC company has ticker ZZZZNOPE`. Run `ll sql --feature watchlist --step unchanged "SELECT count(*) FROM watchlist"`: still `1`.
- **Remove.** Run `ll run --feature watchlist --step remove -- watch remove SPCX`. Exit `0`, stdout `stopped watching SPACE EXPLORATION TECHNOLOGIES CORP`. Run `watch list` as step `list-removed`: the same line now ends `1y  (inactive)`.
- **Remove unknown.** Run `ll run --feature watchlist --step remove-unknown -- watch remove ZZZZ`. Exit `2`, stderr `error: ZZZZ is not on the watchlist`.
- **Re-add.** Run `ll run --feature watchlist --step readd -- watch add SPCX` (no `--years`). Exit `0`, `watching ...`. Run `watch list` as `list-readd`: active again, still `1y`. Run `ll sql --feature watchlist --step one-entity "SELECT (SELECT count(*) FROM entities) AS entities, (SELECT count(*) FROM watchlist) AS watchlist_rows, (SELECT count(*) FROM entity_identifiers) AS identifiers"`: `1`, `1`, `2`.
- **Limit of 25.** Fill the list with 24 more real tickers (about two seconds each, so run it in the background):
  `for t in AAPL MSFT AMZN GOOGL META NVDA TSLA JPM V WMT XOM PG MA HD CVX KO PEP COST MRK AVGO LLY BAC ORCL ABBV; do ll run --feature watchlist --step fill-$t -- watch add $t --years 0 | grep -E "exit code: [^0]|error"; done`
  Any printed line is a failed add (for instance a ticker the SEC no longer lists): replace it with another large company and continue. Then run `ll sql --feature watchlist --step active "SELECT count(*) FROM watchlist WHERE active"`: `25`.
- **26th refused.** Run `ll run --feature watchlist --step limit -- watch add JNJ --years 0`. Exit `2`, stderr `error: The watchlist already has 25 active entries. Remove one with `watch remove TICKER` first.` Run the `active` query again as `active-still-25`: `25`, and no `JNJ` entity: `ll sql --feature watchlist --step no-jnj "SELECT count(*) FROM entity_identifiers WHERE value = 'JNJ'"` gives `0` (the refused add left no entity behind).
- **Slot freed.** Run `watch remove AAPL` (step `free-slot`, exit `0`), then `watch add JNJ --years 0` (step `add-jnj`): exit `0`, `watching JOHNSON & JOHNSON`.
- **Reactivation counts.** Run `ll run --feature watchlist --step reactivate-over-limit -- watch add AAPL`. Exit `2`, the same `already has 25 active entries` error. Final state, `ll sql --feature watchlist --step final "SELECT count(*) FILTER (WHERE active) AS active, count(*) FILTER (WHERE NOT active) AS inactive FROM watchlist"`: `25`, `1`.
- **Proof.** The `watchlist/` evidence folder has every step; the `final` query is the closing state.

## Gotchas

- Run the limit journey last: it leaves 25 active companies, and a `discover` afterwards would look up all of them at the SEC. Do not run `discover` on this state; clean up.
- `watch add` for an existing company without `--years` keeps its years; with `--years` it overwrites them.
- The ticker list is fetched from the SEC each time (a large file); the loop above makes 24 such requests. Do not run it twice.
- Funds and non-US companies cannot be added yet (no feature to verify).
- Covered by pytest only, not here: a second ticker of the same company reusing its entity (`tests/test_watchlist.py::test_second_ticker_of_the_same_company_reuses_the_entity`), because it needs a company with two tickers.

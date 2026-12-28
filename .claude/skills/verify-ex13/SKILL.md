---
name: verify-ex13
description: Verify LedgerLens EX-13 support through the real CLI on real SEC filings (IBM) in an isolated throwaway database and scratch folder. Covers discover queueing the EX-13 of a 10-K with it, `process` reading the EX-13's tagged figures with the contexts and units of the 10-K, the EX-13 left for later when the 10-K original is missing or damaged (also `process --redo`), tracing headline figures and a searched passage back to the EX-13, reading the EX-13 through the MCP server, and a company whose 10-K has no EX-13. Use after changing the exhibits in edgar/finder.py, `_main_original` in processor.py, or how reader/html.py and reader/ixbrl.py take contexts and units.
---

# Verify EX-13 (annual report exhibit)

Some companies (IBM) put their financial statements in the EX-13 exhibit of the 10-K. The product must queue the EX-13 with its 10-K, and read its tagged facts with the contexts and units that only the 10-K holds. This skill uses the shared helper of `verify-ledgerlens`; read that SKILL.md for what each helper command does and for the safety rules.

Pick a run id and define the helper in every shell call, from the repo root (other runs may exist, so the run id is always passed):

```
RUN=ex13$(date +%H%M)   # choose once; reuse the same value in later calls
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py --run "$RUN" "$@"; }
```

It uses the real SEC (IBM about 140 requests, the control company about 90), one CLI process at a time.

## Launch

```
ll launch --skill verify-ex13
```

Ready when the last lines say `launched run <id> ... empty, migrated`.

## Doctor

```
ll doctor
```

Must pass, with all tables at 0 rows. `embedding model cached ... yes` is needed for `features/search.md` without a model download.

## Drive

One run, in this order (each file needs the state the one before left):

1. `features/discover.md`: `watch add IBM --years 1`, `discover` twice. Ends with the download of everything queued.
2. `features/missing-10k.md`: the first `process` (with the 10-K absent), the damaged 10-K, `process --redo`. Ends with every document `parsed`.
3. `features/figures.md`
4. `features/search.md`
5. `features/mcp.md`: the EX-13 through the MCP server, with the run's throwaway reader role.
6. `features/no-ex13.md`: last, because it adds a second company.

The whole IBM queue is downloaded and processed, on purpose. It was 120 documents on 2026-12-28, small enough (the download took under a minute). `download --limit` is no help: it takes the newest first and the 10-K is filed in February, so the limit would have to cover most of the year. `--years 1` is the smallest window the CLI has.

## Evidence

`data/verify-evidence/<id>/` with `discover/`, `setup/`, `missing-10k/`, `figures/`, `search/`, `mcp/`, `no-ex13/`: numbered `NN-<step>.txt` files (command, exit code, output, checks; SQL results; `ll trace` chains), plus `figures/context-from-10k.txt`. Before reporting run `ll scan data/verify-evidence/$RUN .claude/skills`.

## Cleanup

```
ll cleanup
```

Run it after every attempt, failed or not. Expect `real data unchanged: YES`, exit 0, and the evidence folder still there. If a step failed while the 10-K was moved away or tampered, cleanup removes the scratch folder anyway.

## Helpers

`ll launch | doctor | run | sql | check-raw | tamper | corrupt | trace | reader-setup | cleanup | scan` from `verify-ledgerlens/scripts/ll_verify.py`, and `mc call` from `verify-mcp/scripts/mcp_check.py` (`features/mcp.md`). This skill ships no helper of its own.

## Verified how

Driven end to end on 2026-12-28 against the real SEC, on IBM's 10-K for 2025 (filed 2026-02-24) and, as the control, AAPL. `features/mcp.md` was added and driven the same day on the same IBM filing, in a copy of the commit. Numbers quoted in the feature files (documents, blocks, figures) are from that run; assert the relations, not the numbers. Not driven with real filings, covered by pytest only (not run by this skill):

- the 10-K never downloaded, or stored for another company: `tests/test_processor.py::test_ex13_without_its_10k_is_reported_and_left_for_later`
- a 10-K index page that cannot be read (neither file queued), and exhibits such as `EX-13.1`: `tests/test_edgar_finder.py`
- an EX-13 found when a company is added or releases a new 10-K: `tests/test_watchlist.py::test_the_ex13_is_queued_when_a_company_is_added`, `::test_the_ex13_is_queued_when_a_watched_company_releases_it`

---
name: verify-discovery
description: Verify LedgerLens watchlist and discovery through the real CLI against the real SEC in an isolated throwaway database. Covers `watch add/list/remove`, reactivation, unknown tickers, the limit of 25 active entries, and `discover` (queueing filings once, idempotent re-runs, skipping removed companies). Use after changing watchlist.py, edgar/finder.py or the discover/watch commands, or to prove that a company can be followed and its filings found.
---

# Verify discovery (watchlist and discover)

Surface: CLI `python -m ledgerlens watch add|list|remove` and `discover`, and the tables they fill: `entities`, `entity_identifiers`, `watchlist`, `documents` (the download queue, status `queued`). This skill stops at the queue: nothing is downloaded or read. It uses the shared helper of `verify-ledgerlens`; read that skill's SKILL.md for what each helper command does and for the safety rules.

Define the helper in every shell call, from the repo root:

```
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }
```

## Launch

```
ll launch --skill verify-discovery
```

Creates the isolated database `ledgerlens_verify_<id>` (all migrations) and an empty scratch `RAW_DIR`, and snapshots the real data. Ready when the last lines say `launched run <id> ... empty, migrated`. This skill needs no earlier pipeline step: it starts from the empty state. The real SEC is used: `watch add` fetches the ticker list (one request), `discover` fetches the company's filing lists and the index page of each 8-K. Keep to one company with `--years 1` (SPCX: about 28 files) and one CLI process at a time.

## Doctor

```
ll doctor
```

Must pass, and its last line must show every table at 0 rows (`watchlist=0, ... documents=0`). If a table is not empty you are on a used run: clean up and launch again.

## Drive

Use the feature files as recipes, in this order: `features/watchlist.md`, then `features/discover.md` (the second starts from an empty database again: run `ll cleanup` and `ll launch` between them, or follow its preconditions to remove what the first left). Every CLI action is `ll run --feature <area> --step <name> -- <arguments>`, every state check `ll sql --feature <area> --step <name> "<SELECT>"`. See `verify-ledgerlens` for the full command list.

Exit codes to expect: `0` success; `2` for a usage or data error such as an unknown ticker, removing an unwatched ticker, or the 25 limit (`error: ...` on stderr); `discover` exits `1` if any company failed.

## Evidence

`data/verify-evidence/<id>/watchlist/NN-*.txt` and `.../discover/NN-*.txt`, each with the command, exit code, stdout, stderr or the SQL result. Proof for a feature = the action's evidence file plus a read-only `ll sql` view of the state it caused. Evidence holds no environment and no User-Agent. Run `ll scan data/verify-evidence/<id> .claude/skills` before reporting.

## Cleanup

```
ll cleanup
```

Run it after every attempt, failed or not. It compares the real data before and after, drops only this run's database, removes the scratch folder and keeps the evidence. Expect `real data unchanged: YES`. Nothing here starts a process, so there is nothing else to stop.

## Helpers

`ll launch | doctor | run | sql | cleanup | scan` from `verify-ledgerlens/scripts/ll_verify.py`; invocations are in its SKILL.md. This skill ships no helper of its own.

---
name: verify-search
description: Verify LedgerLens `index` and `search` through the real CLI on fictional filings in an isolated throwaway database and scratch folder, offline. Covers making passages for parsed documents (first run, a re-run that does nothing, a re-read or new document indexed again), search by meaning and by exact words, the company filter, odd input, and tracing each result to its block and its place in the original file. Use after changing passages.py, search.py, embedding.py, migrations 0001/0005, or the index and search commands.
---

# Verify index and search

Surface: CLI `python -m ledgerlens index [--limit N]` and `python -m ledgerlens search "text" [--company TICKER] [--limit N]`, the `passages` table they fill, and `documents.indexed_at`. The product promise checked here: every result is an exact quote of one block, found by meaning or by exact words, and can be followed to the document and to its place in the original file (ADR 0004). This skill uses the shared helper of `verify-ledgerlens`; read that SKILL.md for what each helper command does and for the safety rules.

Define the helper in every shell call, from the repo root:

```
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }
```

No SEC request is made: the documents are the fictional filings in `verify-ledgerlens/fixtures/` (two companies, `NWID` and `KSTR`; two 10-Ks, a 10-Q and Forms 4), seeded as downloaded documents and read by the real `process`. They prove reading, indexing and searching, not watch, discover or download (`verify-ledgerlens`, `verify-download` cover those). The embedding model must be cached in `data/models` (doctor says `INFO ... cached ... yes`); without it the first `index` needs the network once, to download the model file only.

## Launch

```
ll launch --skill verify-search
ll seed-corpus --feature setup --step seed
ll run --feature setup --step process -- process
```

Ready when launch says `launched run <id> ... empty, migrated`, the seed step ends `seeded 8 fixture documents (SEEDED, not fetched)` and `process` prints `8 documents, 138 blocks, 100 figures, 10 trades, 0 quarantined` (exit 0). Note the run id (printed by launch, also in `data/verify-evidence/<id>/`). If a run already exists from a crash, pass `ll --run <id> <command>` (`--run` goes before the command) and clean it up.

## Doctor

```
ll doctor
```

Must pass, and its last line must show `documents=8`, `blocks=138`, `figures=100`. Then `ll sql --feature setup --step status "SELECT status, count(*), count(indexed_at) AS indexed FROM documents GROUP BY 1"` must show `parsed | 8 | 0`: nothing is indexed yet. The doctor also prints `INFO` for the cached model.

## Drive

Follow `features/index.md` first, then `features/search.md` on the same run (search needs the passages that index made). Every CLI action is `ll run --feature <area> --step <name> -- <arguments>`; add `--expect`, `--expect-exit`, `--expect-not`, `--expect-rank`, `--expect-count` before the `--` to make the step a check that prints `PASS` or `FAIL` and exits 1 on a failure (see `verify-ledgerlens`). State is read with `ll sql`. Exit codes of the CLI: `0` success (also for no results); `2` for a usage error or an unknown ticker (`error: ZZZZ is not a known ticker` on stderr).

Proof standard: the real CLI, never SQL inserts or internal calls to make passages; the action (command, exit code, output) and the resulting state (`passages`, `indexed_at`, the original file) from a second, read-only view. Negative controls use `ll corrupt` and `ll tamper` on the throwaway database and scratch originals only.

## Evidence

`data/verify-evidence/<id>/index/` and `.../search/` as `NN-<step>.txt`: commands with exit code, stdout, stderr and checks; SQL results; `ll trace passage` chains ending `RESULT: PASS|FAIL`. Nothing records the environment or the User-Agent. Run `ll scan data/verify-evidence/<id> .claude/skills` before reporting.

## Cleanup

```
ll cleanup
```

Run it after every attempt, failed or not. It compares the real data before and after, drops only this run's database and its (unused here) throwaway role, deletes only this run's scratch folder and keeps the evidence. Expect `real data unchanged: YES` and exit 0.

## Helpers

`ll launch | doctor | seed-corpus | seed-sample | run | sql | trace passage | corrupt | tamper | cleanup | scan` from `verify-ledgerlens/scripts/ll_verify.py`. This skill ships no helper of its own.

---
name: verify-processing
description: Verify LedgerLens `process` through the real CLI on real SEC filings in an isolated throwaway database and scratch folder. Covers reading downloaded filings into blocks, figures and insider trades, oldest-first and `--limit`, quarantine of unreadable documents, `process --redo`, the `current_figures` view, and tracing a stored figure or insider trade back to its exact place in the original file (the product's source-trace promise). Use after changing reader/, validator.py, processor.py, a migration or the process command.
---

# Verify processing, quarantine and source trace

Surface: CLI `python -m ledgerlens process [--limit N] [--redo]` (and `download --repair` for a damaged original), and what it writes: `blocks`, `figures`, `insider_trades`, `quarantine`, `documents.status` and the `current_figures` view. The product's core promise, that every figure and trade can be followed back to its document and the exact block in the original file (ADR 0004), is verified here with `ll trace`. This skill uses the shared helper of `verify-ledgerlens`; read that SKILL.md for what each helper command does and the safety rules.

Define the helper in every shell call, from the repo root:

```
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }
```

## Launch

```
ll launch --skill verify-processing
```

Creates the isolated database and an empty scratch `RAW_DIR` and snapshots the real data. Ready when the last lines say `launched run <id> ... empty, migrated`. Processing needs downloaded originals, so the earlier pipeline steps are this skill's start (real SEC, about 30 requests, one process at a time):

```
ll run --feature setup --step add -- watch add SPCX --years 1
ll run --feature setup --step discover -- discover
ll run --feature setup --step download -- download
```

Expect `queued N new documents` then `downloaded N documents` (N about 28, including 10-Q and Form 4 files). If a 10-Q or a Form 4 is missing, say which journeys became unreachable; do not weaken them. If SEC blocks, stop and wait 10 minutes (see verify-download). Offline fallback: `ll seed-sample data/samples/spcx-10q.htm --doc-type 10-Q` makes `process` and the figure trace runnable, but proves nothing about discover or download and has no Form 4.

## Doctor

```
ll doctor
```

Must pass, and the last line must show `documents=N` with `blocks=0, figures=0, insider_trades=0, quarantine=0`. Then `ll sql --feature setup --step status "SELECT status, count(*) FROM documents GROUP BY 1"` must show only `downloaded | N`, and `ll check-raw --feature setup --step raw` must end `PASS`.

## Drive

Two runs, because `quarantine-redo.md` needs documents that are still `downloaded` and `process.md` consumes them:

1. This run (after Launch and setup): `features/process.md`, then `features/trace.md` (it needs the parsed state). Then `ll cleanup`.
2. A second run: `ll launch --skill verify-processing`, the three setup steps again (about 30 more SEC requests, still one process at a time), then `features/quarantine-redo.md`. Then `ll cleanup`.

Everything after the setup is local (no SEC requests), so those steps are fast. Exit codes: `0` success; `1` when any document failed (`FAILED document <id>: <reason>` on stderr) or an original is missing (`FAILED document <id>: original file is missing (...); fetch it again with `download --repair``, status left alone); `2` for a usage error. If the first five documents tried are all missing, the run stops with an error about `RAW_DIR` (pytest only). The damaged-file steps use `download --repair` against the real SEC (one or two requests).

## Evidence

`data/verify-evidence/<id>/process/`, `quarantine-redo/`, `trace/` as `NN-<step>.txt`: commands with exit code, stdout and stderr; SQL results; `ll trace` chains ending `RESULT: PASS|FAIL`. Proof = the command's evidence plus a read-only SQL view of what it stored and, for the trace, a PASS chain plus the negative controls (a damaged original, a flipped sign and a wrong price each make the trace FAIL; `ll corrupt` makes the last two). Nothing records the environment or the User-Agent. Run `ll scan data/verify-evidence/<id> .claude/skills` before reporting.

## Cleanup

```
ll cleanup
```

Run it after every attempt, failed or not. If you damaged or moved an original and the step failed halfway, restore it with `ll tamper <id> --restore` or move it back; cleanup removes the scratch folder either way. It checks the real database and `data/raw` are unchanged, drops only this run's database and keeps the evidence.

## Helpers

`ll launch | doctor | run | sql | check-raw | tamper | corrupt | trace | cleanup | scan` from `verify-ledgerlens/scripts/ll_verify.py`. This skill ships no helper of its own.

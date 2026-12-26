---
name: verify-download
description: Verify LedgerLens `download` and raw storage through the real CLI against the real SEC in an isolated throwaway database and scratch folder. Covers fetching queued documents (with and without `--limit`, newest first), keeping the original bytes under RAW_DIR as `<2 hex>/<sha256><ext>`, recorded hashes and fetch fields, re-runs fetching nothing, `--retry-failed`, and a damaged or missing file on disk repaired with `--repair`. Use after changing downloader.py, edgar/client.py or the download command, or to prove originals are kept intact.
---

# Verify download and raw storage

Surface: CLI `python -m ledgerlens download [--limit N] [--retry-failed | --repair]`, the `documents` rows it updates (`status`, `sha256`, `storage_path`, `content_type`, `fetched_at`, `attempts`, `last_error`) and the original files under `RAW_DIR`. This skill uses the shared helper of `verify-ledgerlens`; read that SKILL.md for what each helper command does and for the safety rules.

Define the helper in every shell call, from the repo root:

```
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }
```

## Launch

```
ll launch --skill verify-download
```

Creates the isolated database and an empty scratch `RAW_DIR`, and snapshots the real data. Ready when the last lines say `launched run <id> ... empty, migrated`. Download needs a queue, so the earlier pipeline steps are part of this skill's start (real SEC, two steps, a handful of requests):

```
ll run --feature setup --step add -- watch add SPCX --years 1
ll run --feature setup --step discover -- discover
```

Expect `watching SPACE EXPLORATION TECHNOLOGIES CORP` and `queued N new documents` (N about 28). If N is 0, there is nothing to download: report the precondition as unmet (try `--years 2`).

## Doctor

```
ll doctor
```

Must pass. Its last line must show `watchlist=1` and `documents=N` after the setup steps, and `blocks=0`. Then `ll sql --feature setup --step queue "SELECT status, count(*) FROM documents GROUP BY 1"` must show only `queued`, and `ll check-raw --feature setup --step empty-raw` must show 0 files.

## Drive

Follow `features/download.md`, then `features/raw-storage.md` on the same run (the second starts from the state the first leaves). The download makes about N requests, at most 8 per second by the app's own limiter: one CLI process at a time, which `ll run` enforces. If a step prints `STOP: SEC is blocking this client` (403/429 or a block page), stop at once, wait at least 10 minutes and report PARTIAL; the app also parks that document for 10 minutes, so retrying earlier proves nothing.

Exit codes: `0` success; `1` if any document failed (`FAILED document <id>: ...` on stderr); `2` for a usage error or `--repair` finding most originals missing (`error: ... is RAW_DIR right? Nothing was downloaded.`).

## Evidence

`data/verify-evidence/<id>/download/NN-*.txt` and `.../raw-storage/NN-*.txt` (command, exit code, stdout, stderr; SQL results; `check-raw` verdicts). Proof for a feature = the command's evidence plus a read-only view of the rows and a `check-raw` of the files. Nothing records the environment or the User-Agent. Run `ll scan data/verify-evidence/<id> .claude/skills` before reporting.

## Cleanup

```
ll cleanup
```

Run it after every attempt, failed or not (also after a damaged-file step that failed halfway: `ll tamper <id> --restore` first if you can, but cleanup removes the scratch folder anyway). It checks the real database and `data/raw` listing are unchanged, drops only this run's database, deletes only this run's scratch folder and keeps the evidence.

## Helpers

`ll launch | doctor | run | sql | check-raw | tamper | cleanup | scan` from `verify-ledgerlens/scripts/ll_verify.py`. This skill ships no helper of its own.

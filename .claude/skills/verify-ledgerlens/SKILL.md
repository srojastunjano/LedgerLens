---
name: verify-ledgerlens
description: Base verification skill for LedgerLens, the CLI plus Postgres database of SEC filings. Use to prove the whole pipeline end to end (watch add, discover, download, process, trace a figure or trade to the original file) in an isolated throwaway database and scratch folder, and for the shared launch, doctor, evidence and cleanup steps and the helper that verify-discovery, verify-download, verify-processing, verify-ex13, verify-search, verify-mcp, verify-web and verify-pr reuse. Reach for it before claiming any LedgerLens change works.
---

# Verify LedgerLens

LedgerLens is a data layer, not an app: its user surface is the CLI `python -m ledgerlens ...` and the Postgres database the CLI fills (`documents`, `blocks`, `figures`, `insider_trades`, `quarantine`, the `current_figures` view) plus the original files under `RAW_DIR`. Two more surfaces sit on top of that data: `index` and `search` (passages, hybrid search; `verify-search`) and a read-only MCP server for agents (`python -m ledgerlens mcp`, with its read-only database role made by `setup-reader`; `verify-mcp`): see `features/README.md`.

You verify by running the real CLI against the real SEC (small history, one process at a time) and reading the database and files it produced. Every run is isolated: its own database `ledgerlens_verify_<id>` on the shared server, its own scratch `RAW_DIR` and, only when `verify-mcp` asks for it, its own throwaway reader role `ledgerlens_verifyrd_<id>`. The real database, the real `ledgerlens_reader` role, `ledgerlens_test` and `data/raw` are never touched. The SEC is only used by the skills that say so; `verify-search` and `verify-mcp` run offline on the fictional filings in `fixtures/`.

Ten skills share this folder's helper:

| Skill | Use it for |
| --- | --- |
| `verify-ledgerlens` (this) | shared helper, end-to-end pipeline journey (`features/pipeline.md`) |
| `verify-discovery` | watch add/list/remove, 25 limit, discover |
| `verify-download` | download, originals on disk, hashes, re-runs |
| `verify-processing` | process, quarantine, redo, insider trades, `current_figures`, source trace |
| `verify-ex13` | the EX-13 of an annual report (IBM): discovery, figures read with the 10-K, missing 10-K, search, trace |
| `verify-search` | `index`, `search` by meaning and words, company filter, odd input, passage trace (offline) |
| `verify-mcp` | the MCP server driven as a real client, refusals, read-only role, real-data comparison (offline) |
| `verify-web` | the local page that adds and deletes companies, driven in real Chromium on an isolated copy (real SEC) |
| `verify-pr` | whether a pull request has been tested enough to merge: six gates over the evidence of the others |
| `verify-now` | one short check of every feature that exists now: PASS, FAIL or NOT CHECKED |

Always work from the repo root. Define the helper once per shell call (shell state may not persist between calls):

```
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }
```

## Launch

```
ll launch --skill verify-ledgerlens
```

(`ll --run <id> launch ...` chooses the run id; the default is the time.) What it does, in order: needs `.venv` (`make setup` if missing); if the Docker container `ledgerlens-db` is not running, runs the documented `make db-up` (it never runs `make db-down`, and never stops, recreates or restarts the container); saves a read-only snapshot of the real data (`real-before.json`); creates scratch folder `data/verify-scratch/<id>/raw` and the database `ledgerlens_verify_<id>`; applies every migration with the app's own `python -m ledgerlens.db` under the isolated environment; checks that the database and `RAW_DIR` are empty.

Ready means: the last line says `launched run <id> ... empty, migrated`. Note the run id. Real environment variables beat `.env`, so every later command runs with `DATABASE_URL`, `RAW_DIR` and the reader role and password set by the helper (the role is the run's own, with an empty password until `reader-setup`, so `setup-reader` can never alter the real `ledgerlens_reader`); never run `python -m ledgerlens` yourself in this repo during a verification, it would use the real database.

If launch fails part way, run `ll cleanup` (it copes with partial state) and launch again.

If several runs exist (a crashed earlier one), pass `ll --run <id> <command>` (`--run` goes before the command), and clean the stale ones up.

## Doctor

```
ll doctor
```

Read-only. Passes only when: the container is up; the run database answers; applied migrations equal `src/ledgerlens/migrations/*.sql`; the app's own settings, loaded in a fresh process, point at the run's database and scratch `RAW_DIR`; the run database is not the real one; `SEC_USER_AGENT` is set (reported only as yes or no); the app's reader role is the run's throwaway one and not the real one (and whether its password is set: no until `reader-setup`). It also prints an `INFO` line saying whether the embedding model is cached (`index` and `search` need it) and the row count of every table. Run it right after launch and whenever a result looks odd. A FAIL means do not drive.

## Drive

Everything goes through the helper, so each step leaves evidence:

```
ll run --feature <area> --step <name> -- <ledgerlens arguments>   # the real CLI, isolated; exit code is passed through
ll sql --feature <area> --step <name> "<SELECT ...>"              # read-only query on the run database
ll check-raw --feature <area> --step <name>                       # originals on disk match the database
ll trace figure|trade|passage --feature <area> --step <name> [--id N] [--concept C] [--doc-type T] [--like TEXT]
ll tamper <document id> [--restore] --feature <area> --step <name>   # damage/restore one scratch original
ll corrupt figures|insider_trades|passages <id> --field F --value V [--restore] --feature <area> --step <name>   # negative control
ll seed-corpus --feature <area> --step <name>         # the fictional fixture filings (offline)
ll reader-setup --feature <area> --step <name>        # the run's throwaway MCP reader role (verify-mcp)
```

`ll run` also takes expectations before the `--`, which turn a step into a check: `--expect-exit N`, `--expect TEXT` and `--expect-not TEXT` (in stdout or stderr), `--expect-rank N:TEXT` (the search result numbered N contains TEXT) and `--expect-count REGEX=N` (N lines match). The step then prints `PASS`/`FAIL` lines and `RESULT: PASS|FAIL`, and exits 1 on any failure, 0 when all pass (an expected non-zero exit is a pass).

- Stop at the first step that does not give its expected result: record it, do not carry on to later steps (they would run on the wrong state), run `ll cleanup`, and report. A network hiccup (`RemoteProtocolError`, timeout: the app shows a raw traceback and exits 1) is the one case worth a single retry of that same step after a minute; if it fails again, report the step as failed, with the evidence file.
- `run` takes a lock: one CLI process at a time, which also keeps you inside SEC's rate limits. If a step prints `STOP: SEC is blocking this client` (HTTP 403/429 or a block page), stop all SEC work for at least 10 minutes. Do not loop.
- `trace` follows a stored figure, insider trade or search passage to its block, document and stored original, re-resolves the block's anchor in the original file with the app's own `resolve_anchor`, and checks that the element there agrees with what was stored. For a figure: the XBRL concept and the value with the element's format, scale and sign applied (a loss must be negative; computed in the helper, not by the app's reader). For a trade: shares, price, shares after, transaction code, acquired or disposed and date, each read from the row's own element (a blank in the filing must be empty in the database). For a passage: that it is an exact part of its block and its words are in the element. Exit 1 means the source trace is broken.
- `corrupt` changes one stored value (a figure's value, a trade's price or shares, a passage's text) in the run's database so a check against the original must fail; `--restore` puts the old value back. It cannot touch the real database (it checks the name) and never anything else.
- `tamper` appends bytes to a stored original in the scratch folder (like a damaged disk) or restores it. It cannot touch anything outside the run's scratch folder.
- Pipeline preconditions (the ladder the other skills reuse), each its own evidence step under feature `setup`:
  1. `ll run --feature setup --step add -- watch add SPCX --years 1`
  2. `ll run --feature setup --step discover -- discover` (about 28 documents for SPCX)
  3. `ll run --feature setup --step download -- download` (about 28 requests)
  4. `ll run --feature setup --step process -- process`
- The full journey over all of it is `features/pipeline.md`.

Proof standard: exercise the real CLI, never SQL inserts or internal functions to create state; show the action (command, exit code, stdout, stderr) and the resulting state (rows, files, hashes) with a read-only second view. Mocks are not used. Where a failure cannot be produced honestly with the real CLI and the real SEC, the feature file says so and names the pytest that covers it; do not substitute a fake and call it proof.

Offline or rate-limited? `ll seed-corpus` (fictional filings, see `fixtures/corpus.json`; used by `verify-search` and `verify-mcp`) or `ll seed-sample data/samples/spcx-10q.htm --doc-type 10-Q` (options `--ticker`, `--cik`, `--published`, `--period-end`, `--title`, `--url` for another company or date) is available: it stores a local sample as a downloaded document so `process` and `trace` can run. Report that run as covering reading, storing, tracing, indexing and searching only: it proves nothing about watch, discover or download. (`data/samples` is git-ignored and may be absent; `fixtures/` is not.)

## Evidence

Everything lands in `data/verify-evidence/<id>/` (git-ignored, survives cleanup):

- `<feature>/NN-<step>.txt`: for CLI steps the command, exit code, stdout and stderr; for `sql`, the query and result; for `trace`, the whole chain and `RESULT: PASS|FAIL`.
- `log.jsonl`: one line per step (feature, step, file, command, exit code).
- `real-before.json`, `real-after.json`, `real-unchanged.txt`: proof the real data is unchanged (including the real reader role's attributes, settings and grants).
- `run.json`: database name and scratch path of the run (no credentials).

Evidence never records the environment, the User-Agent or the database URL. Before reporting, run `ll scan data/verify-evidence/<id> .claude/skills`: it looks for the contact details in `.env`, the home path and the user name, and prints only file names.

In a report, cite evidence files and quote the exit code and the key output line per feature.

## Cleanup

```
ll cleanup
```

Run it after every attempt, failed or not. It: takes the "after" snapshot of the real data and compares with the "before" one (watchlist, entities, documents, blocks, figures, insider trades, quarantine contents, and the `data/raw` listing; `passages` and `documents.indexed_at` are left out because `index` may legitimately change them); stops any MCP server process the run recorded and left alive; drops only this run's database and its throwaway reader role (after `DROP OWNED BY` in that database); deletes only this run's scratch folder; keeps the evidence. Exit 3 means the real data differs, the database or the role is still there, or a server process was left: investigate (another session may have written to the real database legitimately) before trusting the run.

The drop goes through one guard (`guard()` in the helper, called first by the only two functions that issue `DROP DATABASE` and `CREATE DATABASE`) that accepts only `ledgerlens_verify_<alphanumeric id>` and refuses the real database name; roles go through `guard_role()`, which accepts only `ledgerlens_verifyrd_<alphanumeric id>` and refuses the real reader role. Check them any time without risk: `ll guard ledgerlens`, `ll guard ledgerlens_test` and `ll guard --role ledgerlens_reader` print `REFUSED` and exit 3.

The shared container is never stopped. If this run had to start it (launch says so), it stays running; stop it yourself only if the user wants that.

After cleanup confirm: `ll scan` is clean, the evidence folder exists, and `git status --short -uall` is the same as before launch apart from files under `.claude/skills/` (keep the earlier output to compare; `data/` is git-ignored). The helper never writes bytecode into this folder for its own scripts that it imports (`__pycache__` would carry the absolute path of the checkout).

## Helpers

| Command | What it does |
| --- | --- |
| `ll [--run ID] launch [--skill NAME]` | create isolated database and scratch, migrate, snapshot real data |
| `ll doctor` | read-only readiness check |
| `ll run --feature F --step S [--expect...] -- ARGS` | real CLI, isolated, with evidence and optional checks |
| `ll sql --feature F --step S "SELECT ..."` | read-only query, with evidence |
| `ll check-raw --feature F --step S` | every stored document has its original under its sha256; no stray files |
| `ll tamper ID [--restore] --feature F --step S` | damage or restore a scratch original |
| `ll trace figure\|trade\|passage ...` | source trace check |
| `ll corrupt TABLE ID --field F --value V [--restore]` | negative control on the run database |
| `ll seed-sample FILE --doc-type T [...]`, `ll seed-corpus` | offline fallback and fixture filings (see above) |
| `ll reader-setup` | create the run's throwaway reader role (verify-mcp) |
| `ll guard [--role] NAME` | show whether the cleanup guard would accept a database (or role) name |
| `ll cleanup` | compare real data, drop the run database and role, remove scratch |
| `ll scan PATH...` | look for personal data in files |

The helper is `scripts/ll_verify.py` in this folder (executable, Python from the project venv). The other nine skills call it; they do not copy it (`verify-mcp` adds `mcp_check.py` and `verify-web` `web_check.py`, which import it; `verify-pr` uses only its `scan`).

## Verified how

This skill was proven by running it end to end against the real SEC on a stand-in: the same local container and server as the real database, but a separate database. Not covered by the stand-in: a first-ever `make db-up` from no container and no volume (the helper calls it only when the container is stopped), and a fresh machine without `.venv`.

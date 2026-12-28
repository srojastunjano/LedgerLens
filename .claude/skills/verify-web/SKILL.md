---
name: verify-web
description: Verify the LedgerLens local web page (`python -m ledgerlens web`, 127.0.0.1:8082, where a person adds and deletes watched companies) by driving an isolated copy of it in real Chromium, as a user would. In a throwaway database and scratch folder, with the real SEC, it covers adding a company and following its update, delete with confirmation and proof that only that company's rows and files went, refusals (empty, unknown, wrong exchange, LSE, the limit of 25), failures (no database, no SEC contact, server gone, another update running, delete while the database is busy, an update that ends with problems), cross-origin and HTML-name safety, and the layout at 1280 and 375 px in light and dark. Use after changing web.py, web.html, `watchlist.delete_company`, `LedgerLens.command` or the `web` command, or to prove the page works before telling the user it does.
---

# Verify the web page

Surface: the page the user opens at `http://127.0.0.1:8082` (started by `LedgerLens.command` or `python -m ledgerlens web`). One form (ticker symbol, stock exchange, `Add company`), a table of watched companies with a `Delete` button each, a progress panel for the update that follows an add, and a confirmation dialog for delete. Behind it: `src/ledgerlens/web.py` (Starlette, 127.0.0.1 only) and `src/ledgerlens/web.html`. Adding a company stores it, then the page runs `LedgerLens.command --no-open` in the background to load its filings.

This skill drives an isolated copy of the page, never the user's own. The copy runs on a free port, on the run's throwaway database `ledgerlens_verify_<id>` and scratch `RAW_DIR` (made by the shared helper of `verify-ledgerlens`; read that SKILL.md for the safety rules). Its helper, `scripts/web_check.py`, imports the shared one and drives Chromium with Playwright. The user's page on 8082 is only asked "do you answer?" and never driven.

Define both helpers in every shell call, from the repo root (shell state may not persist). `wb` is used because `wc` is a system command:

```
ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }
wb() { .venv/bin/python .claude/skills/verify-web/scripts/web_check.py "$@"; }
```

`--run <id>` goes before the command, for both helpers (optional only when exactly one run exists). Choose a fresh lowercase-alphanumeric id, for example `web5`, and use it in every command below.

## What is real and what is isolated

Isolated: the page process, its database, its `RAW_DIR`, its port. Real, whatever you do:

- The SEC. Adds go to the real SEC (one company is about 8 to 30 documents). On `STOP: SEC is blocking this client` (HTTP 403 or 429) stop all SEC work for at least 10 minutes, run Cleanup, report.
- `data/.update.lock`. An update started by the page runs `LedgerLens.command`, which takes this lock. While a run's update (or the `failures` journey's stand-in) holds it, a real `LedgerLens.command` update is refused with exit code 3 and changes nothing; start it again after the run. Every journey also refuses to start while a live lock exists, so a real update must be finished first.
- `data/logs`. Every `LedgerLens.command` run (also `--start-only`) writes a log `ledgerlens-<time>.log` there and deletes all but the 20 newest, which are the user's. `start` copies the user's logs to the run's scratch folder; `stop` puts back every one an update deleted. The run's own logs stay, so `data/logs` may hold more than 20 until the next real update trims it.
- The Summary printed by an update ("New filings added", "Total documents", "Newest filing") is read from the real database, not the run's: you will see `Total documents: 541` while the page's table shows 8. Never compare it with the table.

## Launch

1. Playwright is not in `pyproject.toml`. Check, and install into `.venv` only when missing (a fresh `.venv` from `make setup` needs it again):

```
.venv/bin/python -c "import playwright" || .venv/bin/python -m pip install playwright
.venv/bin/python -m playwright install chromium
```

(`install chromium` does nothing when the browser is already cached in `~/Library/Caches/ms-playwright`.)

2. The user's real page must answer on 8082 first. Test: `curl -s -m 3 http://127.0.0.1:8082/ | grep -q LedgerLens && echo answers` prints `answers`. Reason: every update the isolated page runs is `LedgerLens.command`, which starts a page on 8082 if none answers, and that page would inherit the throwaway environment and keep running on the user's port, pointing at a database that cleanup drops. `start` refuses (exit 1, `the real page on 8082 does not answer`) when nothing answers. If nothing answers, start the user's page without an update or a browser (this also starts Colima and the database container if they are down, and leaves the page running afterwards, which is the normal state):

```
./LedgerLens.command --start-only --no-open
```

Ready when it prints `Page:     already running` or `Page:     started`. Note the pid: `lsof -nP -iTCP:8082 -sTCP:LISTEN -t`. The run must end with the same pid.

3. Create the run, then start the isolated page:

```
ll --run <id> launch --skill verify-web
wb --run <id> start
```

`launch` ends `launched run <id> ... empty, migrated`. `start` ends with `started our page: pid <p>, port <n> (not 8082), on the run's database and scratch RAW_DIR; 0 companies` and `the user's real page: pid <q>, answering`. It saves the user's logs and records the page's pid and port in the run's scratch folder so `stop` can find it. If `launch` fails part way, run `ll --run <id> cleanup` and launch again.

## Doctor

```
ll --run <id> doctor
wb --run <id> doctor
```

Read-only. `ll doctor` must pass (see `verify-ledgerlens`). `wb doctor` passes only when: our page process is alive and owns its port (not 8082); its environment (read with `ps`) names the run's database and scratch `RAW_DIR`; the page served is `src/ledgerlens/web.html` as it is on disk; the companies it shows are the run database's and not the real ones; the user's real page answers and is the same process as at start; no live update lock; no update running in the page; Playwright launches Chromium. Exit 0 and every line `PASS`. Run it right after `start` and whenever a result looks odd. A FAIL means do not drive: every journey repeats the first seven checks (without the Chromium one) and is not run when one fails.

## Drive

```
wb --run <id> journey NAME
wb --run <id> journey all
wb --run <id> control
```

Journeys: `refusals`, `add`, `delete`, `inactive`, `foreign`, `security`, `layout`, `failures`, `limit`. A journey prints `PASS`/`FAIL` lines and `RESULT: <n> PASS, <m> FAIL`; the command ends with a `summary:` line and exits 0 only when nothing failed. `control` is the negative control of the delete checks; it exits 0 when its checks hold.

- Order in `journey all`, and what each needs from the earlier ones: `refusals` needs an empty run database, so it goes first; `add` adds ANT; `delete` needs ANT (and adds SPCX through the page); `inactive` needs SPCX; `foreign`, `security` and `layout` need only what is there; `failures` needs ANT; `limit` fills the list to 25 active companies, so it goes last. Run single journeys in that order; a journey whose precondition is missing reports a failed `precondition:` line (some name the journey to run first) and drives nothing.
- `control` destroys the run's data (it deletes a company's rows, its originals and one block of another company, in the run database only). Run it after the journeys you want, then Stop and Cleanup.
- Journeys use the page's own controls through ARIA roles and labels (`Ticker symbol`, `Stock exchange`, `Add company`, the status line, `Delete <company name>`, the dialog), and read the run database and `RAW_DIR` as a second, independent view. Nothing is stored by SQL to create state, except where a journey says SCAFFOLDING (the `security` journey renames one company in the run database and restores it; `control`).
- A real update takes minutes: a journey waits up to 15 minutes for it. Do not start another journey meanwhile.
- Stop at the first journey that does not give its expected result: record it, do not carry on to later journeys (they would run on the wrong state), run Stop and Cleanup, and report. Never weaken a check to get a PASS; a product bug found by a check goes under Gotchas of that feature and in the report.
- The feature files say which journey proves which behavior: [features/README.md](./features/README.md).

Proof standard: a real browser on the real page, the action (what was typed and clicked, the message shown, the ARIA snapshot and a screenshot) and the resulting state (rows, files, hashes, size) from a read-only second view. No mocks. A failure that cannot be produced honestly is marked under the feature's Gotchas with the pytest that covers it.

## Evidence

Everything lands in `data/verify-evidence/<id>/` (git-ignored, survives cleanup):

- `web/NN-start.txt`, `NN-doctor.txt`, `NN-server-*.txt` (the isolated pages' own logs), `NN-stop.txt`.
- `web/<journey>/NN-<step>.txt` and `.png`: for a moment of a journey, the page's URL, its ARIA snapshot and the database and files view (rows per table, raw file count, companies) beside a full-page screenshot with the same number; `NN-result.txt` is the journey's `PASS`/`FAIL` list. A journey that fails inside the browser also leaves `stopped-here`. Running a journey again adds files after the old ones.
- `log.jsonl`, `real-before.json`, `real-after.json`, `real-unchanged.txt`, `run.json` as in `verify-ledgerlens`.

Nothing records the environment, the database URL or the User-Agent. Before reporting run `ll scan data/verify-evidence/<id> .claude/skills docs/STATUS.md`; it prints only file names. In a report cite the `RESULT:` line of each journey and the evidence file.

## Cleanup

Always in this order, after every attempt, failed or not:

```
wb --run <id> stop
ll --run <id> cleanup
```

`stop` waits (up to 10 minutes) for an update still running in the page, then stops the pages this run started, each only after `ps` shows its command line carries the run's own port (never by name, never anything on 8082), stops a leftover lock stand-in and removes its lock, puts back the user's logs that rotation deleted, and prints `processes left: 0; ports still listening: 0`, `user's real page: answering, pid <q> (same as at start)` and `update lock: none held`. Exit 0 only then; exit 1 means look. `cleanup` must come after it: it deletes the scratch folder that records the page's pid. It compares the real data with the snapshot taken at launch and must print `real data unchanged: YES`, `dropped database ...: yes; dropped role ...: yes` and exit 0 (exit 3: investigate; another session may have written to the real database legitimately).

Evidence is never removed. After cleanup confirm: the evidence folder is still there; `lsof -nP -iTCP:8082 -sTCP:LISTEN -t` prints the pid from before; `ls data/.update.lock` finds nothing; `ls data/verify-scratch` finds nothing of this run; `ps -axo pid,command | grep "[w]eb.PORT="` shows no page of this run; `ll scan data/verify-evidence/<id> .claude/skills docs/STATUS.md` is clean; `git status --short -uall` is the same as before launch apart from files under `.claude/skills/` (the helper never writes bytecode into this folder).

If `stop` reports `no page recorded` after a crash and a page of this run is still running, find it with the `ps` command above (its command line holds `web.PORT=<port>` with a port other than 8082), stop only that pid with a plain `kill <pid>`, then run `cleanup`.

## Helpers

| Command | What it does |
| --- | --- |
| `wb [--run ID] start` | save the user's logs, start the isolated page on a free port; refuses unless the real page answers |
| `wb [--run ID] doctor` | read-only readiness check, with evidence |
| `wb [--run ID] journey NAME\|all` | drive the page in Chromium and check it against the run database and files |
| `wb [--run ID] control` | negative control of the delete checks (destroys the run's data) |
| `wb [--run ID] stop` | stop what this run started, restore the user's logs, check the real page |
| `ll launch`, `ll doctor`, `ll cleanup`, `ll scan`, `ll run`, `ll sql`, `ll check-raw` | shared helper, see `verify-ledgerlens` |

`scripts/web_check.py` is run with the project's Python, as `wb` above.

## Duration

About 10 to 15 minutes for `journey all` plus start and stop; `start` and the doctors a few seconds; a single `add` about 2 minutes; `delete` about 5 minutes (it adds a second company with about 28 documents); `failures` about 5 minutes (a 30 s wait for a lock, a failed update and a full reload of one company). `limit` adds up to 25 companies without history through the CLI. Time depends on the SEC.

## Verified how

Proven with the real SEC against the stand-in of `verify-ledgerlens` (same local database server, separate database). Not covered by the stand-in: a first-ever `make db-up`, a machine without Playwright or Chromium (the install commands above were not run from nothing), and the user's page being started by this skill's `LedgerLens.command --start-only` from a stopped Colima.

# LedgerLens web page verification map

This is the maintained source for verifying the local page where a person adds and deletes watched companies. Read this index, then use the feature file as the recipe. How to start, stop and clean up is in [SKILL.md](../SKILL.md).

## Baseline preconditions

- Work from the repo root with `.venv` (including Playwright and Chromium, see SKILL.md Launch), the `ledgerlens-db` container running and `SEC_USER_AGENT` set in `.env`.
- The user's own page answers on `127.0.0.1:8082` (SKILL.md Launch, step 2). The run ends with the same process on that port.
- Every run starts as in SKILL.md: `ll --run <id> launch --skill verify-web`, then `wb --run <id> start`, then both doctors. Define `ll() { ... }` and `wb() { ... }` as in SKILL.md. The real SEC is used; the run's database starts empty.
- No `data/.update.lock` held by a real update, and no update running in the page.
- Never drive a page this run did not start, and never port 8082. Never run `python -m ledgerlens web` yourself during a verification.

## Driving conventions

- `wb --run <id> journey <name>`; every journey checks itself, prints `PASS`/`FAIL` lines and `RESULT: <n> PASS, <m> FAIL`, and leaves evidence. Commands are literal: keep names unchanged.
- Run journeys on one run in this order: `refusals`, `add`, `delete`, `inactive`, `foreign`, `security`, `layout`, `failures`, `limit`. `refusals` needs the run database empty; `limit` leaves 25 active companies; `control` destroys data, so it goes last of all.
- Stable handles are ARIA roles and labels: the textbox `Ticker symbol`, the combobox `Stock exchange`, the button `Add company`, the status line (`role=status`), the button named `Delete <company name>`, the `dialog` with buttons `Cancel` and `Delete`.
- Second views come from the run database and `RAW_DIR` (rows per table, files and their sha256), read by the journey itself; `ll sql` and `ll check-raw` are available for your own looks.
- One real update at a time. A journey waits for its update to end before it finishes; do not start a second journey meanwhile.
- Stop at the first journey that fails, run Stop and Cleanup, report.

## Proof and skip reporting

- Capture the action (typed, clicked, message shown: ARIA snapshot and screenshot) and the resulting state (rows, files, size). Every journey step does this in `data/verify-evidence/<id>/web/<journey>/`.
- Report an unreachable path with the attempted command and the unmet precondition. Do not report a skipped entry point as verified through a different path.
- A condition that cannot be produced honestly in the browser is marked in the feature's Gotchas with the pytest that covers it. Those tests are not run by this skill.

## Journeys and features

| Journey | Feature file | Real SEC | Needs first |
| --- | --- | --- | --- |
| `add`, `inactive`, `foreign` | [Add a company](./add-company.md) | yes | `inactive`: `delete` |
| `delete`, `control` | [Delete a company](./delete-company.md) | yes (adds SPCX) | `add` |
| `refusals`, `limit`, and the progress checks of `add`, `failures` | [Progress and failures](./progress-and-failures.md) | yes, except steps (a) to (d) of `failures` | `refusals`: an empty run database; `failures`: `add` |
| `security` | [Safety](./safety.md) | no | a company in the run database |
| `layout` | [Layout](./layout.md) | no | a company in the run database |

- [Add a company](./add-company.md): the form, the update that follows, the row it leaves, adding again, a company that was removed from the watchlist, a company with foreign filings.
- [Delete a company](./delete-company.md): the confirmation dialog, cancel and Escape, what a confirmed delete removes and keeps, space given back, a second delete, re-adding; the negative control.
- [Progress and failures](./progress-and-failures.md): the page while an update runs, refusals that store nothing, the limit of 25, and a page whose surroundings are wrong (no database, no SEC contact, no server, another update, a busy database during delete, an update that ends with problems).
- [Safety](./safety.md): other host names, other websites, content type, listening address, and a company name that contains HTML.
- [Layout](./layout.md): 1280 and 375 px, light and dark, with and without the dialog.

## Not mapped

- The launcher opening the browser or the viewer after an update, starting the page when it is not running, Colima and Docker handling, the lock and the 20-log rotation of `LedgerLens.command`: not driven here (the isolated page runs the launcher with `--no-open`). Covered by `tests/test_launcher.py` (`test_no_open`, `test_page_is_started_when_it_is_not_running`, `test_page_that_does_not_start_is_a_problem_and_the_viewer_opens`, `test_only_the_20_latest_logs_are_kept`, `test_second_run_at_the_same_time_is_refused`, `test_stale_lock_of_a_dead_process_does_not_block`). Not run by this skill.
- The user's real page on 8082 (never driven) and the `Browse the database` link to `http://127.0.0.1:8081` (not clicked; the viewer is not part of this skill).
- The SEC being unreachable or answering with an error, so the page shows `SEC request failed, ...` (502): `tests/test_web.py::test_sec_and_database_failures_are_plain_messages`.
- A launcher that cannot start at all (the page shows `The update could not start: ...`): `tests/test_web.py::test_a_failed_or_missing_update_command_is_reported`. An update that ends with a code other than 0 or 3 is driven (`failures` (f)).
- A lock left by a crashed update (dead process, or a reused pid) not blocking a delete: `tests/test_web.py::test_delete_is_refused_during_an_update_but_not_after_a_crashed_one`.
- Other browsers than Chromium, other operating systems, touch input, screen readers.

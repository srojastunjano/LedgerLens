# LedgerLens verification map

This is the maintained source for verifying the user-facing behavior of LedgerLens. It is split over nine skills. Read the index, open the skill that matches the area, then use its feature file as the recipe.

## Baseline preconditions

- Work from the repo root with `.venv` present and the `ledgerlens-db` container running (`make db-up`, which launch runs if needed).
- Every run starts with `ll launch`: an empty database `ledgerlens_verify_<id>` (all migrations applied) and an empty scratch `RAW_DIR`. Define `ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }`.
- `SEC_USER_AGENT` is set in `.env` (doctor reports yes or no). The real SEC is used, with one company and about a year of history: `watch add SPCX --years 1` queues about 28 files.
- Never drive an instance this run did not launch. Never run `python -m ledgerlens` directly during a verification.
- `ll run` takes optional expectations before the `--` (`--expect-exit`, `--expect`, `--expect-not`, `--expect-rank`, `--expect-count`): the step then prints `PASS`/`FAIL` and `RESULT:` and exits 1 on a failure. Use them when a step has a stated expected result.

## Driving conventions

- Use `ll run --feature <area> --step <name> -- <arguments>` for every CLI action and `ll sql` for every read of state. Commands are literal: keep flags and quoted names unchanged.
- One CLI process at a time. On SEC 403/429 or a block page, stop and wait at least 10 minutes.
- Ids (document ids, figure ids) differ per run: select them with `ll sql`, never hard-code.
- Restore anything you damaged (`ll tamper --restore`). Never remove proof artifacts.

## Proof and skip reporting

- Capture the action (command, exit code, stdout, stderr) and the resulting state (rows, files, hashes) from a second, read-only view.
- Record the feature and entry point with every artifact (`--feature`, `--step` do this).
- Report an unreachable path with the attempted command and the unmet precondition. Do not report a skipped entry point as verified through a different path.
- A failure that cannot be produced with the real CLI and the real SEC is marked in the feature's Gotchas with the pytest that covers it. Those tests are not run by these skills.

## Skills and features

Base skill `verify-ledgerlens` (shared helper, launch, doctor, evidence, cleanup):

- [Pipeline end to end](./pipeline.md) covers add, discover, download, process, re-runs and the source trace of a figure and a trade.

`verify-discovery` (`.claude/skills/verify-discovery/features/`):

- `watchlist.md` covers add, list, remove, reactivation, unknown ticker and the limit of 25 active entries.
- `discover.md` covers queueing, idempotence, which document types and files are queued, and that removed companies are skipped.

`verify-download` (`.claude/skills/verify-download/features/`):

- `download.md` covers `download` with and without `--limit`, `--retry-failed`, originals under `RAW_DIR`, sha256 and re-runs.
- `raw-storage.md` covers the on-disk layout, the match between files and database rows, and a damaged or missing original repaired by `download --repair`.

`verify-search` (`.claude/skills/verify-search/features/`, offline, fictional corpus):

- `index.md` covers `index`: first run, re-run, a re-read document, `--limit`, what is skipped.
- `search.md` covers `search`: by meaning, by exact words, identical text once, the company filter, odd input, the trace of a result to its block and original file, a new document.

`verify-mcp` (`.claude/skills/verify-mcp/features/`, offline, fictional corpus, plus one read-only check on the real database):

- `coverage-and-sources.md`, `figures.md` (restated values), `insider-trades.md` (joint owners, amendments), `untrusted-text-and-bad-input.md`, `read-only-and-refusals.md` (refusals, write attempts), `real-data-check.md` (answers against `data/raw`).

`verify-processing` (`.claude/skills/verify-processing/features/`):

- `process.md` covers reading documents into blocks, figures and insider trades, ordering, limit and re-runs.
- `quarantine-redo.md` covers failed documents, quarantine rows, `process --redo`, a missing original and `download --repair`.
- `trace.md` covers `current_figures` and tracing a stored figure (value, sign, scale) or trade (shares, price, date) back to its place in the original file, with controls that make the trace fail.

`verify-ex13` (`.claude/skills/verify-ex13/features/`, real SEC, IBM):

- `discover.md`, `missing-10k.md`, `figures.md`, `search.md`, `mcp.md`, `no-ex13.md`: the EX-13 of an annual report, from discovery to the MCP server.

`verify-web` (`.claude/skills/verify-web/features/`, real SEC, isolated copy of the page):

- `add-company.md`, `delete-company.md`, `progress-and-failures.md`, `safety.md`, `layout.md`: the local page that adds and deletes companies.

`verify-pr` (`.claude/skills/verify-pr/SKILL.md`, no feature files):

- Six gates that say whether a pull request has been tested enough, from the test suite, planted bugs and the evidence of the skills above.

## Not mapped

- Funds, non-US sources and scheduled runs: not implemented.
- Registering the MCP server with Claude Code or Codex: the agent's own configuration is out of scope (the server is started the way those agents start it, by `verify-mcp`).
- A failing download that needs the SEC to misbehave (backoff, 404, block pages): pytest only, named in each Gotchas.

# Project status

LedgerLens collects official SEC filings into one source-traceable Postgres database that AI agents query through a read-only MCP server. Read `README.md`, `GLOSSARY.md` and `docs/adr/` first; this file says where the project stands and what to do next.

## What works

- Watchlist (`watch add/list/remove`), discovery of new filings, download of originals with sha256, reading of HTML/inline XBRL filings and Form 4 into blocks, figures and insider trades, validation with quarantine, indexing into passages, hybrid search (meaning plus keywords).
- Search: the meaning side is always an exact scan, with no approximate index (one missed about 30% of the best results on real questions). Median and 90th percentile times on the owner's Mac, 54 questions, Postgres with 2 CPUs:

  | Passages | All companies | One large company | One small company |
  | --- | --- | --- | --- |
  | 76,262 (real) | 0.09 / 0.15 s | 0.08 / 0.11 s | 0.05 / 0.07 s |
  | 300,000 | 0.34 / 0.57 s | 0.14 / 0.23 s | 0.10 / 0.17 s |
  | 700,000 | 0.78 / 1.58 s | 0.26 / 0.73 s | 0.20 / 0.67 s |

  Twenty-five companies are estimated at 500,000. About three quarters of the time is the keyword side. Decision: good enough, no more work on it unless the test on the server (issue #5) says otherwise. Keeping the word lists in the row (`toast_tuple_target`) saved 15% but made the table 75% larger, so it was not done.
- MCP server (`python -m ledgerlens mcp`) with 8 read-only tools: `list_companies`, `list_filings`, `compare_filings`, `search_documents`, `list_concepts`, `get_figures`, `get_insider_trades`, `open_source`. It connects as a separate SELECT-only role. Every source has a `block_ref` such as `3f9a1c0b7d2e-91be04c7aa56` (document, place) that stays the same when the document is processed again; `open_source` opens it, or says the place is gone and links to the original filing.
- The same tools over HTTP (`python -m ledgerlens serve`) with personal keys and limits, and the whole server as containers in `deploy/` (Arm and Intel/AMD). Not on the internet yet.
- Local page to add and delete companies (`python -m ledgerlens web`, http://127.0.0.1:8082).
- Ten verify skills under `.claude/skills/` (`verify-now` checks every feature briefly; discovery, download, EX-13, processing, search, MCP, web page, pull request gates, whole pipeline). Each checks the real behaviour; all but the pull request gates run in a throwaway database.
- Current data: Johnson & Johnson, SpaceX, Anthropic, Eli Lilly and AstraZeneca, 1,362 documents, 148,861 blocks, 74,315 figures, 3,708 insider-trade rows, 51,499 passages, filings up to 2026-12-24.
- Search benchmark scripts and results from the index investigation: `data/bench-search/` (git-ignored).

## Decisions

- Architecture decisions are in `docs/adr/` (data layer not application, evidence only, one Postgres with pgvector, every record traceable).
- Single user. Up to 25 companies and funds in total.
- Evidence only: no opinions, no forecasts. Official sources only, no news.
- An LLM is used only for three things: choosing document links on company websites, classifying unclear tables, and reading numbers in sentences.
- Hard ceiling of $20 a month for LLM use.
- A number read by an LLM is stored only if it appears in the source block, and is marked `llm`.
- The EX-13 of an annual report (10-K, 10-KT and their amendments) is always collected with it, both when a company is added and when a watched company files a new one. It is read together with its 10-K, which holds the dates and units of its figures.
- When a value is restated, both the original and the restated value are kept.

## Next steps, in order

a. Done: search for 25 companies (migration 0008, times above).
b. Router and AI extraction with Kimi (Moonshot). First build a small hand-checked test set to measure accuracy and cost. The key is `API_KEY` in `.env`.
c. Scheduled checking and SMS alerts (needs a Twilio account and phone number).
d. US funds.
e. Website finder for presentations and ESG reports, in plain Python with a browser.
f. UK companies, then UK funds (needs a Companies House key).
g. Move to a server, then scheduled reports.
h. Independent final verification of the whole system.

## Known gaps

- Search does not prefer newer filings.
- `figures.label` is empty.
- Numbers in untagged tables and in sentences are not yet figures.
- PDFs are not parsed properly.
- No automatic backups.
- The owner database account is a superuser with a default password. Change it before any server move.
- Form 4 links open raw XML.
- One misplaced heading cell in two proxy "Termination" tables.
- Open question for the user: also collect 20-F, 40-F and 6-K, and insider forms 3 and 5? Today they are skipped with a warning.

## Starting again after a reboot

Double-click `LedgerLens.command` (or run `./LedgerLens.command`): it starts Colima, the database, the viewer and the page to add companies, waits for the database, updates the data and opens the page. `--start-only` starts without updating, `--no-open` skips the browser. Logs: `data/logs/`. Fallback by hand: `colima start && docker start ledgerlens-db ledgerlens-viewer`.

- The database listens on 127.0.0.1:5433. The read-only viewer is at http://127.0.0.1:8081.
- If the containers do not exist, `make db-up` creates the database one; `make migrate` applies migrations (safe to repeat).
- Tests: `make test` (or `.venv/bin/pytest -q`). Each run creates and drops its own `ledgerlens_test_<random>` database. Lint: `make lint` (`.venv/bin/ruff check src tests`; do not run `ruff format`).
- The `.env` file (not in git) holds `DATABASE_URL`, `SEC_USER_AGENT`, `LEDGERLENS_READER_PASSWORD` and `API_KEY`. `.env.example` shows the shape.
- Register the MCP server with an agent (use the absolute path of this project's Python):

```
claude mcp add ledgerlens -- /path/to/LedgerLens/.venv/bin/python -m ledgerlens mcp
```

- Check the server against the real data: `.venv/bin/python .claude/skills/verify-mcp/scripts/mcp_check.py real-check` (read only, ends in `RESULT: PASS`).
- Daily use: `python -m ledgerlens discover`, then `download`, `process`, `index`.

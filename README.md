# LedgerLens

A self-updating, source-traceable database of financial documents about companies and funds, for AI agents to read. See `GLOSSARY.md` and `docs/adr/`.

Current state and next steps: `docs/STATUS.md`.

Currently implemented: the database schema, settings and database access, finding and downloading EDGAR filings, reading HTML/inline XBRL filings and Form 4 into blocks, figures and insider trades, storing them with validation and quarantine, and searching their text by meaning and keywords.

## Start and update (one file)

Double-click `LedgerLens.command` in Finder, or run `./LedgerLens.command` in Terminal. It starts Colima (only if it is stopped), the database, the viewer and the page to add companies, applies pending migrations, then runs discover, download, process and index, and opens the page at http://127.0.0.1:8082 (it links to the viewer at http://127.0.0.1:8081). It ends with a short summary (new filings, total documents, newest filing date, problems). If a step fails, the database and viewer stay up and the later steps that still make sense are run; the exit code is 1.

```
./LedgerLens.command --start-only   # start everything, do not update the data
./LedgerLens.command --no-open      # do not open the browser
```

Only one update runs at a time (a second one says so and exits with code 3). The Mac stays awake while it updates. The full output of each run is in `data/logs/` (the 20 latest are kept). The first double-click may ask macOS for permission to open it; if macOS refuses a downloaded copy, right-click it and choose Open once. The script never stops Colima.

## Adding and deleting companies in the browser

Open http://127.0.0.1:8082 (`python -m ledgerlens web`; `LedgerLens.command` starts it and leaves it running). It only answers this computer.

- **Add**: write the ticker, pick the exchange. The exchange is checked against SEC's list, the company is added to the watchlist and `LedgerLens.command` runs to load its filings (it updates the other companies too). LSE is shown but not available: there is no UK source yet.
- **Delete**: removes the company, its documents and everything taken from them, the original files no other company uses, and gives the disk space back. This differs from `watch remove`, which only stops updates. It cannot run during an update.

## Setup

Requires Python 3.13 and Docker.

```
make setup     # create .venv, install the package with dev tools
cp .env.example .env   # optional; edit as needed
make db-up     # start Postgres + pgvector in Docker on 127.0.0.1:5433 (volume ledgerlens-pgdata)
make migrate   # apply migrations; safe to repeat
make test      # each run creates and drops its own ledgerlens_test_<random> database, so runs can overlap
make lint
make db-down   # stop the container; data stays in the volume
```

## Watching US companies (EDGAR)

Needs `SEC_USER_AGENT` in `.env` (SEC requires contact details in the User-Agent).

```
python -m ledgerlens watch add TICKER [--years N]   # watch a US company; N years of past filings (default 5)
python -m ledgerlens watch list
python -m ledgerlens watch remove TICKER            # stop watching; stored documents stay
python -m ledgerlens discover                       # find new filings of watched companies and queue them
```

At most 25 active entries (companies and funds together). Re-adding a removed company reactivates it. SEC's ticker list decides who holds a ticker: if another watched company held it, `watch add` moves it to the new one.
Default forms: 10-K, 10-KT, 10-Q, 8-K (each with its /A amendment, the EX-99 exhibits of 8-Ks, and the EX-13 of annual reports, where some companies such as IBM put their financial statements), DEF 14A, 4, 4/A, S-1, 424B4. 20-F, 40-F and 6-K are not collected: `watch add` (one extra SEC request) and `discover` print a `WARNING` on stderr, with how many such filings were skipped; it does not change the exit code.
`discover` is safe to run often and commits after each company, so stopping it keeps what it found: each file is queued once, per company (a filing listed under two watched companies is stored for both; the original file is kept once). It exits non-zero if anything failed; the rest is still processed. An 8-K or annual report whose index page cannot be read (HTTP error) fails alone: nothing of that filing is queued, the company's other filings are, and the next run tries it again. An answer that is not an index page (no file table) fails its filing the same way. If SEC answers 403/429, or serves its block page instead of any page or JSON, the run stops at once, keeps what it found and reports it. A missing `SEC_USER_AGENT` in `watch add`, `discover` and `download` prints one `error:` line and exits 2. Connection errors in `watch add` print one `error:` line and exit 1.

## Downloading documents

```
python -m ledgerlens download [--limit N]   # fetch queued documents and keep the original files
python -m ledgerlens download --retry-failed # first queue failed downloads again (not documents that failed in `process`)
python -m ledgerlens download --repair      # check the stored originals against their sha256, fetch damaged or missing ones again
```

Originals go under `RAW_DIR`, as `<2 hex>/<sha256><ext>`; the database stores that path relative to `RAW_DIR`, plus the URL, fetch time and sha256. Identical bytes share one file.
Failed fetches are retried with exponential backoff (5, 10, 20, 40 minutes) and marked `failed` after 5 attempts; 404 and 410 fail at once. Connection errors and timeouts use no attempt (the document waits 5 minutes); an HTTP 5xx does. Three connection errors or 5xx answers in a row mean an outage: the run stops and the rest stays queued. If SEC answers 403/429 or serves a block page, the run stops and that document waits at least 10 minutes. `--retry-failed` queues the failed downloads again.
A file is read as a stream and limited to 100 MB after decoding (a larger one fails at once) and to 5 minutes; only `https://` sec.gov addresses are used. All SEC requests of all processes on this machine share one limit of 8 per second (the next free time is kept in a file next to `RAW_DIR`, `data/edgar-rate-limit` by default, under flock), so running several commands in parallel is safe.
`--repair` checks every stored original and fetches the missing or damaged ones again. New bytes with the stored sha256 only restore the file; if SEC now serves different bytes, the document is reported (`FAILED document ...`) and left as it is, nothing is replaced. A document that failed in `process` because its original was damaged becomes `downloaded` again. If more than half of the originals are missing it stops with an error (wrong `RAW_DIR`?) without downloading.
Safe to run often and in parallel. Prints `FAILED ...` lines on stderr and exits 1 if any document failed. Commits after each document.

## Processing documents

```
python -m ledgerlens process [--limit N] [--redo]   # read downloaded documents into blocks, figures and insider trades
```

Oldest published first; each document is written in one transaction and then marked `parsed`. Form 4 and 4/A go to the Form 4 reader, everything else to the HTML reader. An EX-13 is read together with the 10-K of its filing, which holds the dates and units of its tagged figures; if that original is not available, the EX-13 is reported and left for a later run. Prints the counts of documents, blocks, figures, trades and quarantined rows. A document that cannot be read, validated or stored because of its own content (a reader error, a number the database cannot hold, a failed constraint, an original that no longer matches its sha256, no blocks) is marked `failed` with a short reason, gets a `quarantine` row and a `FAILED document <id>: ...` line on stderr, and the run goes on; the command then exits 1. Problems of the environment (lost connection, full disk or memory, permissions, a missing `RAW_DIR`) stop the run, roll back the document being written and mark nothing. A missing original is only reported with a `FAILED` line and its status is left alone; if the first 5 documents are all missing the run stops, as `RAW_DIR` is probably wrong. Fetch missing or damaged originals again with `download --repair`. A relative `RAW_DIR`, and the default `data/raw`, are relative to the project folder, wherever the command is run from.

Rejected records go to `quarantine` with a stage (`reader` or `validator`), a reason, the block if there is one and the full record as payload; their blocks are kept. Checks: a document without blocks fails; a 10-K, 10-K/A or 10-Q without figures gets a warning row; every reader issue gets a row; a figure or trade must point at a block of its document; tagged figures with the same concept, unit, period and dimensions must agree within rounding (value plus or minus half a unit at its `decimals`), otherwise all conflicting ones are quarantined.

`--redo` also takes parsed documents and those that failed in reading (never download failures) and replaces their blocks, figures, trades (and passages, which hang off blocks) and unresolved quarantine rows. If a redo cannot read a parsed document, that document keeps its blocks, figures, trades and quarantine rows and stays `parsed`; the failure goes in `last_error` and in one quarantine row ("redo failed, earlier data kept: ...", replaced by the next failed redo, removed by a successful one), and the command exits 1. Use it after the reader improves.

`current_figures` gives one row per entity, concept, unit, period and dimensions: normally the figure from the most recently published document, but a rounded restatement does not hide a more precise value it agrees with (rule in `migrations/0004_current_figures.sql`).

`insider_trades` has one row per reporting owner and reported row of a Form 4 or 4/A. A joint filing stores each row once per owner, so count blocks once. Use `current_insider_trades` to avoid counting a trade twice when a later 4/A corrects it: it leaves out a row only when a later 4/A restates exactly that row (the amounts may differ). Anything doubtful is kept: a row with `amended_by` set belongs to a filing that was later amended, so check both before quoting it.

## Searching passages

```
python -m ledgerlens index [--limit N]                        # make searchable passages for parsed documents
python -m ledgerlens search "text" [--company TICKER] [--limit N]
```

Embeddings are computed on this machine with `fastembed` and `BAAI/bge-small-en-v1.5`; no document text or query leaves it. Only the model file is downloaded, once, into `data/models` (git-ignored); the first `index` or `search` needs the network for that.

`index` takes parsed documents whose `indexed_at` is NULL, newest first, one transaction each (safe to run in parallel); `process` sets it back to NULL whenever it rewrites a document's blocks, so a re-read document is indexed again. A passage is an exact part of one paragraph or table block, so it can be quoted: blocks over the model's 512-token limit (counted with its own tokenizer, together with the context line) are cut at sentence or table-row boundaries. The embedded input is a context line (company, document type, period or filing date, section path; for later parts of a long table also its first row) plus the passage; `passages.context` keeps the line and the keyword index includes it, at a lower weight than the passage. Skipped: Form 4 row tables (use `insider_trades`; their footnotes and remarks are indexed) and blocks with fewer than 4 words of two or more letters (page numbers, stray symbols, "Table of Contents"). Identical embedded input is embedded once per run.

`ledgerlens.search.search(conn, query, *, entity_id, doc_types, published_from, published_to, limit)` combines the closest passages by meaning and the best keyword matches (any query word, stemmed; stop words ignored) with reciprocal rank fusion. The meaning side is always an exact scan of every passage that matches the filters, with no approximate index (on real questions one shared only about 70% of the real top 10, and a filter could drop results). Times are in `docs/STATUS.md`. Identical text is returned once, from the most recently published document, with the ids of the others in `other_document_ids`. `search` prints the URL, plus `#id` when the block's anchor is an id (paragraph and table anchors are XPaths, shown after the URL).

## Connecting Claude Code and Codex (MCP)

`python -m ledgerlens mcp` runs a read-only MCP server on stdio (the agent starts it; nothing listens on a port). It connects to the database only as a separate login role that can `SELECT` and nothing else, never as the owner account: if the role is missing, is a superuser, or can write anything, it prints why and exits with status 2 before serving. Every query runs in a READ ONLY transaction with a 15 second server-side `statement_timeout`.

One-time setup:

```
# 1. put a long random value in .env (never commit it):  LEDGERLENS_READER_PASSWORD=...
python -m ledgerlens setup-reader     # creates the role (name: LEDGERLENS_READER_ROLE, default ledgerlens_reader) or updates it; safe to repeat
```

`setup-reader` runs as the owner: it creates the role if missing (or resets its password), grants `CONNECT`, `USAGE` on the schema and `SELECT` on all tables and views, takes back everything else, sets default privileges so later migrations' tables are readable, and revokes `TEMPORARY` on the database from everyone. Run it again after changing the password. The server uses the host, port and database name of `DATABASE_URL` (not its user or password) and the password from `.env` or the environment.

Register it with the agent, using the absolute path of this project's Python (the password is read from the project's `.env`, so no secret goes into the agent's configuration):

```
claude mcp add ledgerlens -- /path/to/LedgerLens/.venv/bin/python -m ledgerlens mcp
codex mcp add ledgerlens -- /path/to/LedgerLens/.venv/bin/python -m ledgerlens mcp
```

The same tools over HTTP: `python -m ledgerlens serve [--port 8000]` answers at `http://127.0.0.1:8000/mcp`, on this machine only. No sessions; the database connections are shared and at most 4 tools run at once. Every request needs a key, sent as `Authorization: Bearer <key>`; each key may make 60 tool calls a minute and 2,000 a day. Keys and the record of use (key, tool, time, duration, length of the answer; never the question) live in their own database, which the login that checks them can read without having any right on the filings.

```
python -m ledgerlens setup-access        # once, after setting LEDGERLENS_GATE_PASSWORD in .env
python -m ledgerlens keys create NAME    # shows the key, only this time
python -m ledgerlens keys list
python -m ledgerlens keys revoke NAME    # stops working on the next request
```

The whole server in containers (Caddy for HTTPS, the MCP server, a loader that collects new filings daily, and Postgres) is in `deploy/`. Copy `deploy/env.example` to `deploy/.env`, fill it in, and run in that folder:

```
docker compose up -d --build                     # the first start
docker compose run --rm admin keys create NAME   # the commands about keys
docker compose exec loader python -m ledgerlens watch add JNJ && docker compose restart loader   # add a company and load it now
```

To update to new code, prepare the database before the running server is replaced, so that a failure leaves it as it is:

```
docker compose build && docker compose stop loader && docker compose run --rm admin \
    && docker compose up -d && docker compose restart caddy && docker image prune -f
```

Only Caddy's ports are open, and it passes on only `/mcp` and `/health`. Filings, originals and keys are in volumes that survive restarts and updates (`docker compose down -v` deletes them). On the owner's Mac with the real data (76,262 passages) the containers used about 420 MB idle and 450 MB after searching, besides the files the system keeps in memory.

 `/health` says `ok` when the data can be read.

Tools: `list_companies` (coverage), `list_filings` (what was filed, newest first; one entry per filing with its exhibits), `compare_filings` (paragraphs and headings added, removed or reworded between a report and the previous one of its type, with the blocks of both; text that only moved, page footers and tables are not reported), `search_documents`, `list_concepts`, `get_figures` (current value, plus the original and restated values with their own sources), `get_insider_trades` (a row reported by several owners is shown and totalled once), `open_source` (a block with context, document details and a link into the original; the link includes `#:~:text=` only when it was checked against the stored original file). Text taken from documents comes back in fields named `quoted_*` and the server tells the agent to treat it as data, never as instructions. Responses are capped (about 40,000 characters; limits of 20 to 100 items); a cut response says `truncated` and how to narrow the query. The embedding model loads on the first search, from the local cache, with no network.

# Real data check

A strictly read-only check of the user's real database through the real server, exactly as an agent registered with `claude mcp add` or `codex mcp add` would use it: nothing is set in the server's environment, so it reads the project's own `.env` and connects as the real reader role. Every figure, trade and passage it returns is compared with the original file stored under `data/raw`, read independently of the app.

This check creates no database, no role and no scratch files, writes nothing to the real database or `data/raw`, and needs no `launch`. It makes no SEC request. It needs the real database running, `LEDGERLENS_READER_PASSWORD` in `.env` and `setup-reader` already run for the real role (that is what makes the user's agent work); if either is missing, the check reports FAIL at the first call and you report the precondition as unmet.

## Sub-features

- `real-figures` compares each returned figure (value with scale, sign and format, concept, period) with the inline XBRL element in the original, for the current value and, if restated, every earlier one.
- `real-trades` compares each returned trade (shares, price, date, code, form, derivative or not, the set of owners) with the row in the original Form 4 XML.
- `real-passages` finds each returned passage's text in its original and checks text-fragment links.
- `real-hashes` finds every original under `data/raw` by the hash the server reports and recomputes it.
- `real-size` shows a very wide request stays within the answer cap and says how to narrow.
- `real-unchanged` shows the real data and the real reader role are the same before and after.

## How to get to it (user POV)

- The agent's `list_companies`, `get_figures`, `get_insider_trades`, `search_documents` and `open_source`, then the user opens the original file.

## Driving it with mc

Preconditions:

- `ledgerlens-db` running with the real data (JNJ and SPCX at the time of writing), `.env` with the reader password, `data/raw` with the originals, the model cached.

- **Run it.** `mc real-check`. It prints one `PASS` or `FAIL` line per comparison and ends `compared N figure versions, M trades and K passages with the originals`, then `real data unchanged ...`, `RESULT: PASS`, exit `0`. Reference run: 12 figure versions, 13 trades, 9 passages. It writes `data/verify-evidence/realmcp<timestamp>/` with `real-before.json`, `real-after.json` and the `real-check/01-compare.txt` of all lines.
- **What it compares.** `list_companies` shows `JNJ` and `SPCX`. For `SPCX` `us-gaap:Assets` (instants), `SPCX` `us-gaap:NetIncomeLoss` (quarterly), `JNJ` `us-gaap:NetIncomeLoss` (annual) and the first revenue concept `list_concepts` finds for `JNJ`: three figures each, each opened with `open_source` (`sha256_of_original` found under `data/raw`, hash recomputed, then the element with the block's `#id` in the file: concept name, period start and end from its context, number with format, scale and sign applied, equal to the returned `value`). A restated figure would have its original and each restatement checked from its own document (`JNJ` has none in the sampled concepts; the loop over `get_figures ... include_dimensions` checks any it finds). Trades of `SPCX` (six, and three by value) and `JNJ` (four): each trade's block is opened, the anchor path is walked in the original XML by counting element children, and shares, price, shares after, date, code, form type (`4` or `4/A`), derivative or not and the set of reporting owner names are compared; several owners in one filing must appear as several `reporting_owners` of one trade. Passages: three searches (`JNJ` manufacturing risk, `SPCX` rocket launches, a dividend question across both): each returned `quoted_text` (without a trailing ` ...`) must be inside the original's text (paragraphs, ignoring whitespace) or have all its words in it (tables), and a `text_fragment` link must start at words that occur once. The widest `get_figures` (`JNJ` revenue words, `include_dimensions` true, `limit` 100) must be at most 40,000 characters and, if cut, say `how_to_narrow`.
- **The check can fail.** Point it at a folder with no originals: `mkdir -p data/verify-scratch/empty-raw` then `mc real-check --raw data/verify-scratch/empty-raw`: exit `1`, every `original found under data/raw` line is `FAIL ... [missing]` and the comparisons are skipped or FAIL, `RESULT: FAIL`. Remove the folder afterwards (`rmdir data/verify-scratch/empty-raw`, and `rmdir data/verify-scratch` if it is then empty). The real `data/raw` is only read in both runs.
- **Proof.** The `realmcp<timestamp>/real-check/01-compare.txt` evidence has every comparison; `real-unchanged` is its last check: `snapshot before and after equal` (counts and content hashes of `watchlist`, `entities`, `entity_identifiers`, `documents`, `blocks`, `figures`, `insider_trades`, `quarantine`, the `data/raw` file listing, and the real reader role's attributes, settings and grants).

## Gotchas

- Strictly read only: the server's role can only `SELECT`; the helper opens the database only for the before and after snapshots (read-only transactions). `documents.indexed_at` and `passages` are left out of the snapshot because `index` may change them legitimately; another session may also write between the snapshots (a real change shows as `FAIL real data unchanged`: look at which key changed before blaming the server).
- The values compared are whatever the database holds now: the check has no hard-coded numbers except the companies, concepts and queries it asks about, so it keeps working as the data grows. A new company or a renamed concept needs the list in `mcp_check.py` adjusted.
- Quotes of table blocks are compared by words only; paragraph quotes are exact (whitespace ignored). A bullet laid out as a table cell joins its text without a space.
- The server connection uses the host, port and database of the real `DATABASE_URL` and the real reader password from `.env`; neither is printed.
- Restated figures and `4/A` amendments are not present in the real data sampled (SPCX has none and JNJ's sampled concepts have no restatement): those behaviors are proven on the throwaway corpus (`figures.md`, `insider-trades.md`), not on real data.
- A real-data answer can legitimately differ from a naive reading of the filing (for example a loss shown in parentheses is stored negative): that is what the comparison encodes.

# The EX-13 through the MCP server

An agent gets the annual report to shareholders like any other document: it finds a passage of the EX-13, opens it, and asks for a figure that only the EX-13 holds, with its value, period and source. The server connects as the run's own throwaway reader role.

## Sub-features

- `ex13-mcp-search` returns an EX-13 passage from `search_documents`.
- `ex13-mcp-open` opens it with `open_source`: the EX-13 document, its text, the hash of its original.
- `ex13-mcp-figure` returns a figure of the EX-13 from `get_figures` with the right value, period and source document.
- `ex13-mcp-negative` fails when the expected value is wrong.

## How to get to it (user POV)

- An agent connected to `python -m ledgerlens mcp` calls `search_documents`, `open_source` and `get_figures`.

## Driving it with mc

Preconditions: `search.md` done (every document `parsed` and indexed). The server, client and checks are those of `verify-mcp` (`scripts/mcp_check.py`; read that SKILL.md for `--expect`). Define in every shell call of this file, after `RUN` and `ll`:

```
mc() { .venv/bin/python .claude/skills/verify-mcp/scripts/mcp_check.py --run "$RUN" "$@"; }
one() { ll sql --feature mcp --step "$1" "$2" | sed -n 2p; }
Q='performance above expectations across all key financial metrics'
B=$(one block "SELECT b.id FROM blocks b JOIN documents d ON d.id = b.document_id WHERE d.doc_type = 'EX-13' AND b.text ILIKE '%$Q%' ORDER BY b.seq LIMIT 1")
SHA=$(one sha "SELECT sha256 FROM documents WHERE doc_type = 'EX-13'")
DOC=$(one doc "SELECT id FROM documents WHERE doc_type = 'EX-13'")
REV="FROM current_figures f JOIN blocks b ON b.id = f.block_id JOIN documents d ON d.id = b.document_id WHERE d.doc_type = 'EX-13' AND f.concept = 'us-gaap:Revenues' AND f.dimensions = '{}' AND f.period_end = d.period_end AND f.period_start = date_trunc('year', d.period_end)::date ORDER BY f.id LIMIT 1"
F=$(one figure "SELECT f.id $REV")
V=$(one value "SELECT trim_scale(f.value) $REV")
FB=$(one figure-block "SELECT f.block_id $REV")
END=$(one end "SELECT f.period_end $REV")
ARGS="{\"company\":\"IBM\",\"concept\":\"us-gaap:Revenues\",\"period\":\"annual\",\"period_end_from\":\"$END\",\"period_end_to\":\"$END\"}"
```

- **Reader role.** `ll reader-setup --feature mcp --step reader`: the role `ledgerlens_verifyrd_<id>` with flags `(True, False, False, False, False, False)`. Once per run.
- **Find the passage.** `mc call search_documents --feature mcp --step search --args "{\"query\":\"$Q\",\"company\":\"IBM\",\"limit\":3}" --expect "results.0.doc_type==EX-13" --expect "results.0.document_id==$DOC" --expect "results.0.block_id==$B" --expect "results.0.quoted_text~=performance above expectations"`: `RESULT: PASS`.
- **Open it.** `mc call open_source --feature mcp --step open --args "{\"block_id\":$B,\"context_blocks\":1}" --expect "document.doc_type==EX-13" --expect "document.company_ticker==IBM" --expect "document.sha256_of_original==$SHA" --expect "block.quoted_text~=performance above expectations" --expect "link~=sec.gov/Archives"`: `RESULT: PASS`.
- **The figure.** `mc call get_figures --feature mcp --step figure --args "$ARGS" --expect "count==1" --expect "figures.0.value==$V" --expect "figures.0.unit==USD" --expect "figures.0.period_start==${END%%-*}-01-01" --expect "figures.0.period_end==$END" --expect "figures.0.source.doc_type==EX-13" --expect "figures.0.source.document_id==$DOC" --expect "figures.0.source.block_id==$FB"`: `RESULT: PASS`. Reference: 67535000000 for 2025.
- **The value against the original.** `ll trace figure --id $F --feature mcp --step trace`: the element in the EX-13 file, scale and sign applied, equals the stored value the server returned: `RESULT: PASS`.
- **The check can fail.** `mc call get_figures --feature mcp --step wrong-value --args "$ARGS" --expect "figures.0.value==1"`: exit `1`, `FAIL  figures.0.value==1  [got <V>]`, `RESULT: FAIL`.

## Gotchas

- The quoted words are from IBM's report for 2025; with a later report pick another sentence, as in `search.md`.
- The EX-13 tags the same revenue in several tables, so the figure's block is taken from `current_figures`, the one row per fact that the server answers from.
- The figure is a full-year flow on purpose: a year-end balance is repeated by the 10-Qs, so `get_figures` would cite the newest of those and not the EX-13.
- The server has the database, scratch `RAW_DIR`, role and password of this run only; `ll cleanup` drops the role and reports `MCP server processes left: 0`.

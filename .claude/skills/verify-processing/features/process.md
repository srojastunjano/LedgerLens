# Process

A user turns downloaded originals into data: each document's text becomes ordered blocks (headings, paragraphs, tables, tagged facts), tagged numbers become figures, and Form 4 rows become insider trades. Oldest published documents go first, `--limit` caps the count, each document is written all or nothing, and a second run reads nothing.

## Sub-features

- `proc-limit` reads the N oldest published documents first.
- `proc-all` reads the rest; every document ends `parsed`; counts are printed.
- `proc-blocks` stores ordered blocks with kind, section, anchor and text.
- `proc-figures` stores tagged figures, each pointing at a block of its own document.
- `proc-trades` stores Form 4 transactions and holdings, one per reporting owner and row.
- `proc-rerun` reads nothing the second time.

## How to get to it (user POV)

- `python -m ledgerlens process [--limit N]` after `download`.
- Read `blocks`, `figures`, `insider_trades`, `quarantine` and `documents.status` with SQL.

## Driving it with ll

Preconditions:

- Setup steps done (`watch add SPCX --years 1`, `discover`, `download`), `ll doctor` passes, `ll sql --feature process --step before "SELECT status, count(*) FROM documents GROUP BY 1"` shows only `downloaded | N` with N at least 4.

- **Limit, oldest first.** Run `ll run --feature process --step limit2 -- process --limit 2`. Exit `0`, stdout `2 documents, B blocks, F figures, T trades, Q quarantined` (B above 0; F and T may be 0 because the oldest filings are prospectuses). Run `ll sql --feature process --step oldest "SELECT (SELECT array_agg(id ORDER BY published_at, id) FROM documents WHERE status = 'parsed') = (SELECT array_agg(id) FROM (SELECT id FROM documents ORDER BY published_at, id LIMIT 2) x) AS the_two_oldest"`: `True`.
- **The rest.** Run `ll run --feature process --step rest -- process`. Exit `0`, stdout `N-2 documents, ...`. Run `ll sql --feature process --step parsed "SELECT status, count(*) FROM documents GROUP BY 1"`: only `parsed | N`. Add the two counts: they equal the totals from `ll sql --feature process --step totals "SELECT (SELECT count(*) FROM blocks) AS blocks, (SELECT count(*) FROM figures) AS figures, (SELECT count(*) FROM insider_trades) AS trades, (SELECT count(*) FROM quarantine) AS quarantine"`.
- **Blocks.** Run `ll sql --feature process --step block-kinds "SELECT kind, count(*), count(*) FILTER (WHERE anchor <> '') AS with_anchor FROM blocks GROUP BY 1 ORDER BY 2 DESC"`: kinds among `heading paragraph table fact`, `count` equals `with_anchor`. Run `ll sql --feature process --step block-order "SELECT count(*) AS documents, count(*) FILTER (WHERE n = maxseq + 1) AS contiguous FROM (SELECT document_id, count(*) n, max(seq) maxseq FROM blocks GROUP BY 1) x"`: equal. Documents with no blocks cannot be `parsed`: `ll sql --feature process --step no-blocks "SELECT count(*) FROM documents d WHERE status = 'parsed' AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.document_id = d.id)"` gives `0`.
- **Figures.** Run `ll sql --feature process --step figure-ownership "SELECT count(*) AS figures, count(*) FILTER (WHERE d.entity_id = f.entity_id) AS same_entity, count(*) FILTER (WHERE b.kind = 'fact') AS on_fact_blocks FROM figures f JOIN blocks b ON b.id = f.block_id JOIN documents d ON d.id = b.document_id"`: `figures` equals `same_entity`, and `on_fact_blocks` is most or all of them. Run `ll sql --feature process --step figure-sample "SELECT d.doc_type, f.concept, f.value, f.unit, f.period_start, f.period_end, f.dimensions, f.decimals, f.method FROM figures f JOIN blocks b ON b.id = f.block_id JOIN documents d ON d.id = b.document_id WHERE d.doc_type = '10-Q' AND f.concept = 'us-gaap:Assets' ORDER BY d.published_at, f.id LIMIT 3"`: rows with a `USD` value, a period, `dimensions` (`{}` or a breakdown such as a segment) and method `xbrl`. The same concept and period can appear several times with different dimensions.
- **Trades.** Run `ll sql --feature process --step trade-sample "SELECT t.insider_name, t.relationship, t.security, t.is_derivative, t.is_holding, t.trade_date, t.code, t.acquired_disposed, t.shares, t.price, t.shares_after FROM insider_trades t ORDER BY t.id LIMIT 5"`: names, SEC transaction codes (single capital letters), dates; holdings have empty `trade_date`, `code` and `shares`. Run `ll sql --feature process --step trade-blocks "SELECT count(*) AS trades, count(DISTINCT block_id) AS rows_reported, count(*) FILTER (WHERE d.doc_type IN ('4', '4/A')) AS from_form4 FROM insider_trades t JOIN blocks b ON b.id = t.block_id JOIN documents d ON d.id = b.document_id"`: `trades` equals `from_form4`, and `rows_reported` is at most `trades` (a row with several owners appears once per owner).
- **Re-run.** Run `ll run --feature process --step rerun -- process`. Exit `0`, stdout `0 documents, 0 blocks, 0 figures, 0 trades, 0 quarantined`. Run the `totals` query again as `totals-again`: unchanged.
- **Proof.** The `process/` evidence shows the limit run, the rest, the SQL views and the zero re-run.

## Gotchas

- Counts depend on what SPCX filed: assert relations (the two oldest, parsed equals N, re-run zero), not numbers.
- The processing order is by publish time, not by id; `--limit` after a failure still counts failed documents as tried.
- A missing original is not a quarantine case: `process` reports it with a `FAILED` line and leaves the status alone (see `quarantine-redo.md`).
- Quarantine is usually 0 for clean filings; the natural validator warnings (a 10-K, 10-K/A or 10-Q with no figures, tagged figures that disagree) cannot be produced on demand with real filings. They are covered by pytest, not run here: `tests/test_processor.py::test_reader_issues_and_missing_figures_are_quarantined`, `::test_conflicting_tagged_figures_are_all_quarantined_with_their_block`, `::test_figure_without_a_block_is_rejected_and_the_rest_kept`, `::test_trade_without_a_block_is_rejected`, `::test_error_mid_document_leaves_nothing_half_written` and the reader tests in `tests/test_reader.py`, `tests/test_form4.py`. If the run does show quarantine rows from real data, report them: they are findings, not failures of this journey.
- Money amounts come scaled in the filing (`254,045` with scale 6): the stored value is the full number; compare through `ll trace`, not by eye.

# Search the EX-13

The text of the annual report to shareholders is searchable, and a result leads back to its place in the EX-13.

## Sub-features

- `ex13-index` makes passages for the EX-13.
- `ex13-search` returns an EX-13 passage by its words and by meaning.
- `ex13-passage-trace` traces it to the EX-13 original.

## How to get to it (user POV)

- `python -m ledgerlens index`, then `search "..." --company IBM`.

## Driving it with ll

Preconditions: every document `parsed`.

- **Index.** `ll run --feature search --step index --expect-exit 0 -- index` (all documents, under two minutes on a laptop CPU), then `ll sql --feature search --step passages "SELECT d.doc_type, count(p.id) AS passages FROM passages p JOIN blocks b ON b.id = p.block_id JOIN documents d ON d.id = b.document_id WHERE d.doc_type IN ('10-K','EX-13') GROUP BY 1 ORDER BY 1"`: the EX-13 has about a thousand passages, more than the 10-K.
- **By words.** `ll run --feature search --step words --expect-exit 0 --expect-rank "1:EX-13" --expect-rank "1:performance above expectations" -- search "performance above expectations across all key financial metrics" --company IBM --limit 3`: `PASS`; result 1 is the EX-13, section `Financial Performance Summary`, with the sec.gov URL of the `_d2.htm` file.
- **Trace.** `ll trace passage --like "performance above expectations across all key financial metrics" --doc-type-filter EX-13 --feature search --step trace-passage`: names the EX-13 document, `passage words missing from the element: none`, `RESULT: PASS`.
- **By meaning.** `ll run --feature search --step meaning --expect "EX-13" -- search "results for the year beat what the company had expected on every important measure" --company IBM --limit 5`: the same paragraph is among the results (third in the reference run, behind newer filings).

## Gotchas

- The quoted words are from IBM's report for 2025. With a later annual report pick a sentence of its own: `ll sql --feature search --step candidate "SELECT left(p.text, 300) FROM passages p JOIN blocks b ON b.id = p.block_id JOIN documents d ON d.id = b.document_id WHERE d.doc_type = 'EX-13' AND b.section = 'Financial Performance Summary' ORDER BY b.seq, p.seq LIMIT 5"`.
- Ranking by meaning depends on everything else indexed: assert presence, not rank.
- Generic searching behaviour (filters, odd input, negative controls on passages) belongs to `verify-search`.

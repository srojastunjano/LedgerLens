# A company without an EX-13

Most companies keep their statements in the 10-K. Nothing extra is queued for them and their 10-K is read as before.

## Sub-features

- `noex13-queue` queues the 10-K with no EX-13.
- `noex13-process` reads the 10-K with its own contexts: figures stored, nothing quarantined or failed.

## How to get to it (user POV)

- `watch add`, `discover`, `download`, `process` for another company (AAPL).

## Driving it with ll

Preconditions: the IBM files of this run are done and everything is `parsed` (this adds a second company, about 90 requests).

- **Queue.** `ll run --feature no-ex13 --step add -- watch add AAPL --years 1`, `ll run --feature no-ex13 --step discover --expect-exit 0 -- discover`, then `ll sql --feature no-ex13 --step queued "SELECT d.doc_type, count(*) FROM documents d JOIN entity_identifiers i ON i.entity_id = d.entity_id AND i.scheme = 'ticker' WHERE i.value = 'AAPL' GROUP BY 1 ORDER BY 1"`: a `10-K` row and no `EX-13` row.
- **Read.** `ll run --feature no-ex13 --step download --expect-exit 0 -- download`, then `ll run --feature no-ex13 --step process --expect-exit 0 --expect "0 quarantined" --expect-not "FAILED" -- process`.
- **Result.** `ll sql --feature no-ex13 --step annual "SELECT i.value AS ticker, d.doc_type, d.status, count(f.id) AS figures, (SELECT count(*) FROM documents x WHERE x.filing_ref = d.filing_ref AND x.doc_type LIKE 'EX-13%') AS ex13 FROM documents d JOIN entity_identifiers i ON i.entity_id = d.entity_id AND i.scheme = 'ticker' LEFT JOIN blocks b ON b.document_id = d.id LEFT JOIN figures f ON f.block_id = b.id WHERE d.doc_type LIKE '10-K%' GROUP BY i.value, d.id ORDER BY 1"`: `AAPL | 10-K | parsed | <hundreds or more> | 0` next to `IBM | 10-K | parsed | ... | 1`. Then `ll check-raw --feature no-ex13 --step raw`: `PASS`.

## Gotchas

- IBM queues nothing new in this `discover`: only AAPL rows are added.
- If AAPL ever files an EX-13, or has no 10-K in the window, pick another company with a 10-K and no EX-13 and say which. Offline, the finder's case is `tests/test_edgar_finder.py` (the annual reports there have no EX-13 unless a test adds one).

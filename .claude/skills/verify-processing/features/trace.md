# Source trace and current figures

Every stored figure and insider trade can be followed back to the document it came from and to the exact place in the original file: the block's anchor, resolved in the stored original, finds the element the number was read from. `current_figures` gives one row per fact (the latest value), while older values stay stored and traceable.

## Sub-features

- `trace-figure` follows a tagged figure to its element in the original HTML (anchor by element id) and checks concept and scaled number.
- `trace-figure-old` follows a figure that `current_figures` no longer shows.
- `trace-figure-negative` follows a figure shown as a loss (the filing's `sign="-"`) and checks the stored value is negative.
- `trace-trade` follows an insider trade to its row in the original Form 4 XML (anchor by position) and checks shares, price, shares after, code, acquired/disposed and date.
- `trace-detects-wrong-value` fails when a stored sign or price no longer matches the original.
- `trace-detects-damage` fails when the stored original no longer matches its sha256.
- `current-one-row` shows one row per entity, concept, unit, period and dimensions.
- `current-keeps-old` keeps superseded values in `figures`.

## How to get to it (user POV)

- Query `figures`, `current_figures`, `insider_trades`, join to `blocks` (anchor, section, kind) and `documents` (url, sha256, storage_path), then open the original file under `RAW_DIR` at the anchor.
- `resolve_anchor(content, anchor)` from `ledgerlens.reader` is the app's own function for that last step; `ll trace` calls it.

## Driving it with ll

Preconditions:

- `features/process.md` has been driven on this run: every document is `parsed`, `figures` and `insider_trades` are not empty, and a 10-Q exists (`ll sql --feature trace --step have-10q "SELECT count(*) FROM documents WHERE doc_type = '10-Q' AND status = 'parsed'"` at least 2 for the older-value steps).

- **Figure trace.** Run `ll trace figure --concept us-gaap:Assets --feature trace --step figure-assets`. Exit `0`, last line `RESULT: PASS`. The output shows the figure (`us-gaap:Assets`, a `USD` value), its block (`kind fact`, anchor like `#f-61`, section such as `Part I. Financial Information > Item 1. Financial Statements > Consolidated Balance Sheets`), the document (`10-Q`, filing number, the sec.gov URL), the stored original path with its sha256, `anchor resolves to <nonFraction>`, the same text in the stored block, `element's XBRL name: us-gaap:Assets` equal to the concept, and a line like `element shows 254,045 x 10^6 = 254045000000; figure value 254045000000`.
- **Another figure.** Run `ll trace figure --feature trace --step figure-default` (no concept: the most recent tagged figure of the newest 10-Q). Exit `0`, `RESULT: PASS`.
- **Trade trace.** Run `ll trace trade --feature trace --step trade`. Exit `0`, `RESULT: PASS`. The output shows the trade (insider, code, shares), the block (`kind table`, anchor a position path like `/*[1]/*[8]/*[1]`), the document (`4`, an `.xml` URL), `anchor resolves to <nonDerivativeTransaction>` (or another row element) with its text, and one line per field, `shares: stored 511289725; element 511289725`, `price: stored None; element None` (a trade without a price stays empty), `shares_after`, `code`, `acquired_disposed`, `trade_date`.
- **A trade with a price.** Pick one: `ll sql --feature trace --step priced "SELECT t.id, t.code, t.shares, t.price FROM insider_trades t WHERE t.price > 0 ORDER BY t.id LIMIT 2"`. Run `ll trace trade --id <id> --feature trace --step trade-priced`: exit `0`, `price: stored 105.318; element 105.318` style, `RESULT: PASS`.
- **A figure shown as a loss.** Pick one: `ll sql --feature trace --step negative "SELECT f.id, f.concept, f.value FROM figures f JOIN blocks b ON b.id = f.block_id WHERE f.value < 0 AND f.method = 'xbrl' AND b.kind = 'fact' ORDER BY f.id LIMIT 3"` (for example `us-gaap:RetainedEarningsAccumulatedDeficit`, `-41852000000`). Run `ll trace figure --id <id> --feature trace --step figure-negative`: exit `0`, `element shows 41,852 x 10^6, sign - = -41852000000; figure value -41852000000`, `PASS`.
- **Superseded figure still traceable.** Find one: `ll sql --feature trace --step superseded "SELECT f.id, f.concept, f.value, d.doc_type, d.published_at::date AS from_document FROM figures f JOIN blocks b ON b.id = f.block_id JOIN documents d ON d.id = b.document_id WHERE NOT EXISTS (SELECT 1 FROM current_figures c WHERE c.id = f.id) AND f.method = 'xbrl' ORDER BY d.published_at, f.id LIMIT 3"`. Take an `id` and run `ll trace figure --id <id> --feature trace --step figure-superseded`: exit `0`, `RESULT: PASS`.
- **Current figures, one row per fact.** Run `ll sql --feature trace --step current-counts "SELECT (SELECT count(*) FROM figures) AS figures, (SELECT count(*) FROM current_figures) AS current_figures, (SELECT count(*) FROM (SELECT DISTINCT entity_id, concept, unit, period_start, period_end, dimensions FROM figures) k) AS distinct_facts, (SELECT count(*) FROM (SELECT 1 FROM current_figures GROUP BY entity_id, concept, unit, period_start, period_end, dimensions HAVING count(*) > 1) d) AS facts_with_two_current"`: `current_figures` equals `distinct_facts`, `facts_with_two_current` is `0`, and `figures` is at least `current_figures`.
- **Older values kept.** Run `ll sql --feature trace --step by-document "SELECT d.doc_type, d.published_at::date, count(*) FILTER (WHERE c.id IS NOT NULL) AS current, count(*) FILTER (WHERE c.id IS NULL) AS superseded FROM figures f JOIN blocks b ON b.id = f.block_id JOIN documents d ON d.id = b.document_id LEFT JOIN current_figures c ON c.id = f.id GROUP BY 1, 2 ORDER BY 2"`: both 10-Qs have current rows, the older one has more superseded rows (500 against 154 in the reference run), and the superseded rows are still in `figures`.
- **Negative control.** Take the document id printed by the Assets trace (`document <id>:`). Run `ll tamper <id> --feature trace --step tamper`, then the same trace as step `figure-after-tamper`: exit `1`, `RESULT: FAIL: original does not match its sha256`. Run `ll tamper <id> --restore --feature trace --step restore`, then the trace again as `figure-after-restore`: exit `0`, `PASS`.
- **Negative controls on values (the repaired checks can fail).** Flip the sign of the loss in the throwaway database: `ll corrupt figures <id> --field value --value 41852000000 --feature trace --step flip-sign` (the positive number), then `ll trace figure --id <id> --feature trace --step figure-flipped`: exit `1`, `RESULT: FAIL: figure value 41852000000 differs from the element's value -41852000000 (scale and sign applied)`. Restore with `ll corrupt figures <id> --field value --restore --feature trace --step unflip` and trace again: `PASS`. Change a price: `ll corrupt insider_trades <id> --field price --value 105.00 --feature trace --step bad-price`, then `ll trace trade --id <id> --feature trace --step trade-bad-price`: exit `1`, `RESULT: FAIL: price stored 105.00 but the element says 105.318`; restore (`--restore`, step `restore-price`) and trace again: `PASS`.
- **Proof.** The `trace/` evidence holds the full chains: figure to block to document to original to element, the trade chain, the failing controls (damaged original, flipped sign, wrong price) and their restores.

## Gotchas

- `ll trace` checks consistency between database and original; it does not render the page. A PASS says the anchor finds exactly one element and that element agrees with what was stored, with sign and scale applied by the helper itself (it does not use the app's reader, so the check cannot agree with itself).
- Before the sign and price checks were added, a figure with the wrong sign passed and a wrong price was never compared; the controls above are what keep that from coming back.
- A trade block is a rendered table of the whole row (with filing header and footnotes); its anchor points at the row element of the XML, so only the fields of the row (shares, price, shares after, code, acquired/disposed, date) are compared, each from its own element, not the block text.
- Amounts are scaled, signed and formatted in the filing (`254,045` with `scale="6"`; `sign="-"` for a loss; `0,45` in the comma-decimal format; a dash for zero); the helper applies them. Formats it does not read (number words) are reported as "value not compared".
- Facts can repeat with different `dimensions`; the default pick is the newest tagged figure by id, which may be a cover-page figure such as shares outstanding.
- Not exercised with real filings, covered by pytest: restatement rules (a rounded restatement not hiding a precise value, chains of restatements) in `tests/test_processor.py::test_view_*` and `tests/test_schema.py::test_current_figures_returns_restated_value`; with one company over a year the view is exercised on duplicates between two 10-Qs, not on genuine restatements. Anchor resolution for every block of the reader fixtures: `tests/test_reader.py::test_every_anchor_resolves_to_the_element_it_describes`, `tests/test_form4.py::test_every_anchor_resolves_to_the_element_it_describes`.

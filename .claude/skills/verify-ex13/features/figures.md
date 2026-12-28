# Figures of the EX-13

The user gets the company's financial statements as figures: values from the EX-13, periods and units from the contexts and units in the 10-K, each traceable to its element in the EX-13.

## Sub-features

- `ex13-figures` stores the tagged facts of the EX-13, none quarantined, each with a period end and a unit.
- `ex13-context` takes period and unit from the 10-K (the EX-13 declares none).
- `ex13-trace` traces headline figures to the EX-13 original.
- `ex13-trace-negative` fails when a stored value is changed.

## How to get to it (user POV)

- Query `figures`, `current_figures`, joined to `blocks` and `documents`.

## Driving it with ll

Preconditions: `missing-10k.md` done (or, on its own, one plain `process` after `discover.md`). Define in every shell call of this file:

```
FROMX="FROM figures f JOIN blocks b ON b.id = f.block_id JOIN documents d ON d.id = b.document_id"
HEAD="$FROMX WHERE d.doc_type = 'EX-13' AND f.dimensions = '{}' AND f.period_end = d.period_end AND (f.period_start IS NULL OR f.period_start = date_trunc('year', d.period_end)::date) AND f.concept IN ('us-gaap:Revenues','us-gaap:NetIncomeLoss','us-gaap:GrossProfit','us-gaap:EarningsPerShareDiluted','us-gaap:NetCashProvidedByUsedInOperatingActivities','us-gaap:Assets','us-gaap:CashAndCashEquivalentsAtCarryingValue','us-gaap:StockholdersEquity')"
```

- **Stored.** `ll sql --feature figures --step stored "SELECT d.doc_type, d.status, count(f.id) AS figures, count(*) FILTER (WHERE f.period_end IS NULL) AS no_period_end, count(*) FILTER (WHERE coalesce(f.unit, '') = '') AS no_unit, count(*) FILTER (WHERE f.period_start IS NOT NULL) AS durations, count(*) FILTER (WHERE f.period_start IS NULL) AS instants, (SELECT count(*) FROM quarantine q WHERE q.document_id = d.id) AS quarantine $FROMX WHERE d.doc_type IN ('10-K','EX-13') GROUP BY d.id ORDER BY d.id"`: the EX-13 has thousands of figures, far more than the 10-K (3525 against 20), `0` without period end or unit, both durations and instants, `0` quarantine.
- **Headline figures.** `ll sql --feature figures --step headline "SELECT DISTINCT ON (f.concept) f.id, f.concept, f.value, f.unit, f.period_start, f.period_end $HEAD ORDER BY f.concept, f.id"`: at least 5 rows. Flows run from 1 January to the 10-K's period end; balances have no start; money is `USD`, EPS `USD/shares`. Reference: Revenues 67535000000, NetIncomeLoss 10593000000, Assets 151880000000, EPS diluted 11.17.
- **Trace each.** `for id in $(ll sql --feature figures --step ids "SELECT DISTINCT ON (f.concept) f.id $HEAD ORDER BY f.concept, f.id" | grep -E '^[0-9]+$'); do ll trace figure --id $id --feature figures --step trace-$id; done`: every chain names the EX-13 document and URL and ends `RESULT: PASS`.
- **Periods and units come from the 10-K.** The trace compares value and concept, not the period, so read the originals:

```
S=data/verify-scratch/$RUN/raw
K=$S/$(ll sql --feature figures --step path-10k "SELECT storage_path FROM documents WHERE doc_type = '10-K'" | sed -n 2p)
X=$S/$(ll sql --feature figures --step path-ex13 "SELECT storage_path FROM documents WHERE doc_type = 'EX-13'" | sed -n 2p)
{
for f in $X $K; do echo "$f contexts=$(grep -o '<xbrli:context[ >]' $f | wc -l) units=$(grep -o '<xbrli:unit[ >]' $f | wc -l)"; done
for a in $(ll sql --feature figures --step anchors "SELECT DISTINCT ON (f.concept) substr(b.anchor, 2) $HEAD ORDER BY f.concept, f.id" | grep '^f-'); do
  e=$(grep -o "<ix:nonFraction[^>]*id=\"$a\"[^>]*>" $X)
  c=$(echo "$e" | grep -o 'contextRef="[^"]*"' | cut -d'"' -f2)
  u=$(echo "$e" | grep -o 'unitRef="[^"]*"' | cut -d'"' -f2)
  echo "$a $(echo "$e" | grep -o 'name="[^"]*"')"
  echo "  context $c: $(grep -o "<xbrli:context id=\"$c\">.\{0,400\}" $K | sed 's#</xbrli:context>.*##' | grep -o '<xbrli:period>.*</xbrli:period>')"
  echo "  unit $u: $(grep -o "<xbrli:unit id=\"$u\">.\{0,250\}" $K | sed 's#</xbrli:unit>.*##;s#<xbrli:unit id="[^"]*">##')"
done
} | tee data/verify-evidence/$RUN/figures/context-from-10k.txt
```

  The EX-13 line shows `contexts=0 units=0`, the 10-K line many; each period and unit printed equals the headline row of the same concept.
- **A second view.** `ll sql --feature figures --step vs-10q "SELECT x.concept, x.period_end, x.value AS ex13, q.value AS in_10q, count(*) OVER () AS differing FROM (SELECT f.* $FROMX WHERE d.doc_type = 'EX-13') x JOIN (SELECT f.* $FROMX WHERE d.doc_type = '10-Q') q ON q.concept = x.concept AND q.unit = x.unit AND q.period_start IS NOT DISTINCT FROM x.period_start AND q.period_end = x.period_end AND q.dimensions = x.dimensions WHERE abs(q.value - x.value) > 0.001 * abs(x.value)"`: `0 rows`. The 10-Qs repeat the year-end balances, so the same period and unit must give the same value within the 10-Q's rounding. Then `ll sql --feature figures --step shared "SELECT count(*) AS shared, count(*) FILTER (WHERE q.value = x.value) AS identical FROM (SELECT f.* $FROMX WHERE d.doc_type = 'EX-13') x JOIN (SELECT f.* $FROMX WHERE d.doc_type = '10-Q') q ON q.concept = x.concept AND q.unit = x.unit AND q.period_start IS NOT DISTINCT FROM x.period_start AND q.period_end = x.period_end AND q.dimensions = x.dimensions"`: hundreds shared, nearly all identical (1148 and 1136).
- **Negative control.** Take the Revenues id `R` and value from `headline`. `ll corrupt figures R --field value --value 1 --feature figures --step corrupt`, `ll trace figure --id R --feature figures --step trace-corrupted`: exit `1`, `RESULT: FAIL: figure value 1 differs from the element's value ...`. `ll corrupt figures R --field value --restore --feature figures --step restore`, trace again as `trace-restored`: `PASS`.

## Gotchas

- `ll trace figure --concept us-gaap:Revenues --doc-type EX-13` can pick a segment figure or a prior year; choose by id as above.
- Not every company tags `us-gaap:Revenues` or `GrossProfit`; with another company adapt the concept list.
- The `section` of a figure's block can be wrong: in the reference run IBM's income statement, balance sheet and cash flow figures are all under `Critical Audit Matters`, the last heading the reader recognised before the statements. Values, periods and units are not affected; report it, do not assert the section.
- `current_figures` shows the newest filing's value of a fact, so year-end balances there come from a 10-Q, not the EX-13.

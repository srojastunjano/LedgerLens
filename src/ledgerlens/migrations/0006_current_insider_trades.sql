-- For a 4/A: the date of the original filing it amends (the filing's dateOfOriginalSubmission),
-- for the whole filing. NULL for a Form 4 and for a 4/A that does not say.
ALTER TABLE insider_trades ADD COLUMN original_submitted date;
-- Rows stored before this column existed: read it back from the header row of their block.
UPDATE insider_trades i
SET original_submitted = (r.cell ->> 1)::date
FROM blocks b, jsonb_array_elements(b.table_data -> 'rows') AS r(cell)
WHERE b.id = i.block_id AND r.cell ->> 0 = 'Amends filing submitted'
    AND r.cell ->> 1 ~ '^\d{4}-\d{2}-\d{2}$';

-- The insider trades to count: every row, except those a later 4/A restates.
--
-- THE RULE. A row O is left out when a row R exists such that all of these hold:
--   1. R is in a 4/A, published after O's document (published_at, then document id), found
--      under the same entity.
--   2. R and O belong to the same filing: the 4/A's original_submitted is the date O's filing
--      was filed. For a Form 4 that is its published_at as a New York date (EDGAR dates Form 4
--      filings by New York time); for an earlier 4/A it is its own original_submitted. A 4/A
--      without original_submitted matches nothing.
--   3. Same insider_cik and same issuer_cik.
--   4. The same row: equal security, is_derivative, is_holding, trade_date, code,
--      acquired_disposed, ownership, ownership_nature, and for derivatives exercise_price,
--      expiration_date and underlying_security (NULL equals NULL). Not compared, because an
--      amendment exists to correct them: shares, price, shares_after, underlying_shares.
--   5. Exactly one row has that key in O's document and exactly one in R's document, for this
--      insider and issuer. With several alike (fills at different prices on one day) nothing
--      says which was restated, so nothing is matched.
-- Every other row stays, so an amendment that restates only some rows hides only those, and
-- a doubtful match hides nothing. Of several amendments the latest restating a row wins:
-- each earlier row is left out by the next later one that restates it.
--
-- Kept rows say where they come from: doc_type '4/A' and original_submitted mark an
-- amendment's rows. amended_by is the latest later 4/A of the same filing, insider and issuer
-- (same entity) when there is one: the row was kept because that amendment does not restate it
-- exactly, so it may be an uncorrected original, or restated with a changed key (for example a
-- new nature of ownership), or one of several alike. Check both before quoting it.
-- Like every row here, a row of a joint filing exists once per owner: count blocks once.
CREATE VIEW current_insider_trades AS
WITH k AS (
    SELECT i.id, b.document_id, d.doc_type, d.published_at,
        CASE WHEN d.doc_type = '4/A' THEN i.original_submitted
            ELSE (d.published_at AT TIME ZONE 'America/New_York')::date END AS filed_on,
        count(*) OVER (PARTITION BY d.id, i.insider_cik, i.issuer_cik, i.security, i.is_derivative,
            i.is_holding, i.trade_date, i.code, i.acquired_disposed, i.ownership,
            i.ownership_nature, i.exercise_price, i.expiration_date, i.underlying_security
        ) AS alike
    FROM insider_trades i
    JOIN blocks b ON b.id = i.block_id
    JOIN documents d ON d.id = b.document_id
)
SELECT i.*, k.document_id, k.doc_type, k.published_at,
    (SELECT a.document_id
     FROM k a JOIN insider_trades r ON r.id = a.id
     WHERE a.doc_type = '4/A' AND a.filed_on = k.filed_on
        AND (a.published_at, a.document_id) > (k.published_at, k.document_id)
        AND r.entity_id = i.entity_id AND r.insider_cik = i.insider_cik
        AND r.issuer_cik = i.issuer_cik
     ORDER BY a.published_at DESC, a.document_id DESC
     LIMIT 1) AS amended_by
FROM insider_trades i
JOIN k ON k.id = i.id
WHERE NOT EXISTS (
    SELECT 1
    FROM k a
    JOIN insider_trades r ON r.id = a.id
    WHERE a.doc_type = '4/A' AND a.filed_on = k.filed_on
        AND (a.published_at, a.document_id) > (k.published_at, k.document_id)
        AND r.entity_id = i.entity_id AND r.insider_cik = i.insider_cik
        AND r.issuer_cik = i.issuer_cik
        AND r.security IS NOT DISTINCT FROM i.security
        AND r.is_derivative = i.is_derivative AND r.is_holding = i.is_holding
        AND r.trade_date IS NOT DISTINCT FROM i.trade_date
        AND r.code IS NOT DISTINCT FROM i.code
        AND r.acquired_disposed IS NOT DISTINCT FROM i.acquired_disposed
        AND r.ownership IS NOT DISTINCT FROM i.ownership
        AND r.ownership_nature IS NOT DISTINCT FROM i.ownership_nature
        AND r.exercise_price IS NOT DISTINCT FROM i.exercise_price
        AND r.expiration_date IS NOT DISTINCT FROM i.expiration_date
        AND r.underlying_security IS NOT DISTINCT FROM i.underlying_security
        AND a.alike = 1 AND k.alike = 1
);

-- Half a unit at `decimals`: the rounding a figure carries. NULL decimals means exact.
CREATE FUNCTION figure_half_unit(decimals integer) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN decimals IS NULL THEN 0 ELSE 0.5 * power(10::numeric, -decimals) END
$$;

-- Latest value per fact (entity, concept, unit, period, dimensions).
-- Each figure has an interval: its value plus or minus half a unit at its decimals. Two figures
-- agree when their intervals overlap. Precision ranks decimals from low to high, exact (NULL)
-- highest. "Later" means from a more recently published document (ties: higher document id);
-- inside one document, the more precise figure is later (ties: higher figure id).
--
-- A later figure g supersedes f when g is at least as precise as f, or g disagrees with f.
-- The only figure that does not supersede an earlier one is a later, less precise figure that
-- agrees with it: a rounded restatement ("$0.8 billion") never hides the precise value it
-- agrees with. A real restatement supersedes even when it is less precise.
-- The current figure is the earliest one that no later figure supersedes. Such figures agree
-- with each other and get less precise the later they are, so this is also the most precise.
-- Chain: old precise P1, restated precise P2, newest rounded R agreeing with P2. P2 supersedes
-- P1, R does not supersede P2, so P2 is current.
-- Restated older values stay in figures.
CREATE OR REPLACE VIEW current_figures AS
SELECT DISTINCT ON (f.entity_id, f.concept, f.unit, f.period_start, f.period_end, f.dimensions)
    f.*, b.document_id, d.published_at
FROM figures f
JOIN blocks b ON b.id = f.block_id
JOIN documents d ON d.id = b.document_id
WHERE NOT EXISTS (
    SELECT 1
    FROM figures g
    JOIN blocks gb ON gb.id = g.block_id
    JOIN documents gd ON gd.id = gb.document_id
    WHERE g.entity_id = f.entity_id AND g.concept = f.concept AND g.unit = f.unit
        AND g.period_start IS NOT DISTINCT FROM f.period_start
        AND g.period_end = f.period_end AND g.dimensions = f.dimensions
        AND ((gd.published_at, gd.id) > (d.published_at, d.id)
            OR (gd.id = d.id
                AND (coalesce(g.decimals, 1000), g.id) > (coalesce(f.decimals, 1000), f.id)))
        AND (coalesce(g.decimals, 1000) >= coalesce(f.decimals, 1000)
            OR abs(g.value - f.value) > figure_half_unit(g.decimals) + figure_half_unit(f.decimals))
)
ORDER BY f.entity_id, f.concept, f.unit, f.period_start, f.period_end, f.dimensions,
    d.published_at, d.id;

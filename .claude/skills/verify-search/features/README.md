# LedgerLens search verification map

This is the maintained source for verifying `index` and `search`. Read this index, then use the feature file as the recipe.

## Baseline preconditions

- Work from the repo root with `.venv` present and the `ledgerlens-db` container running (`make db-up`, which launch runs if needed).
- Every run starts with `ll launch --skill verify-search`, then `ll seed-corpus` and `process` (see SKILL.md): an isolated database `ledgerlens_verify_<id>` holding 8 parsed fictional documents, an empty `passages` table, no SEC request. Define `ll() { .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py "$@"; }`.
- The embedding model is cached in `data/models` (no network).
- Never drive an instance this run did not launch. Never run `python -m ledgerlens` directly during a verification: it would use the real database.

## The corpus

Fictional, in `.claude/skills/verify-ledgerlens/fixtures/`, described by `corpus.json`:

- `NWID` Northwind Widgets Inc: a 10-K for 2024 and one for 2025 (the same paragraphs repeat), and Forms 4 and 4/A (one has a `remarks` paragraph that is indexed).
- `KSTR` Kestrel Aerospace Corp: a 10-Q for June 2025 with a launch log of 90 numbers.
- Facts used below: the paragraph "We buy all of our electric motors from one company ..." is in both 10-Ks of NWID; "Our Zephyrwood plant in Gdansk produces the model WX-4410 widget ..." only in the 2024 10-K; "Attackers could encrypt our computer systems and demand a ransom ..." only in the 2024 10-K, with element id `risk-cyber`; KSTR has "Our rocket engines come from a single-source supplier ...".

## Driving conventions

- `ll run --feature <area> --step <name> -- <arguments>` for every CLI action, `ll sql` for every read of state. Commands are literal: keep flags and quoted text unchanged. The `--expect*` options turn a step into a check.
- Ids (document ids, passage ids) differ per run: select them with `ll sql`; this corpus is seeded in a fixed order, so document `1` is the 2024 10-K, `2` the 2025 10-K, `3` the 10-Q.
- Restore anything you corrupted (`ll corrupt ... --restore`, `ll tamper --restore`).

## Proof and skip reporting

- Capture the action (command, exit code, output) and the resulting state from a second, read-only view.
- Report an unreachable path with the attempted command and the unmet precondition. Do not report a skipped entry point as verified through a different path.
- A failure that cannot be produced with the real CLI is marked in the feature's Gotchas with the pytest that covers it. Those tests are not run by this skill.

## Skills and features

- [Index](./index.md) covers `index`: first run, re-run, a re-read document, a new document, what is skipped.
- [Search](./search.md) covers `search`: by meaning, by exact words, the company filter, odd input, and tracing results to the original file.

## Not mapped

- Search through the MCP server (`search_documents`): `verify-mcp`.
- Filters by document type or date: reachable only through `ledgerlens.search.search` and the MCP tool, not the CLI.
- Parallel `index` runs (`FOR UPDATE SKIP LOCKED`): pytest only.

# LedgerLens MCP verification map

This is the maintained source for verifying the MCP server. Read this index, then use the feature file as the recipe.

## Baseline preconditions

- Work from the repo root with `.venv` present, the `ledgerlens-db` container running (`make db-up`) and the embedding model cached in `data/models`.
- Every isolated run starts as in SKILL.md: `ll launch --skill verify-mcp`, `seed-corpus`, `process`, `index`, `reader-setup`. Define `ll() { ... }` and `mc() { ... }` as in SKILL.md. No SEC request is made.
- The corpus (`.claude/skills/verify-ledgerlens/fixtures/corpus.json`) is fictional. Document ids in this run: `1` NWID 10-K 2024, `2` NWID 10-K 2025, `3` KSTR 10-Q June 2025, `4` NWID Form 4 joint filing (2026-03-02), `5` NWID Form 4 (2026-03-10), `6` its 4/A, `7` NWID Form 4 (2026-03-20), `8` its 4/A. Figure ids: `1`..`5` document 1, `6`..`96` document 3, `97`..`100` document 2. Insider trade ids: `1` to `6` document 4 (three rows, two owners each), `7` document 5, `8` document 6, `9` document 7, `10` document 8.
- Never drive a server this run did not start. Never run `python -m ledgerlens` directly during a verification; `mc` and `ll` set the environment for it.

## Driving conventions

- `mc call TOOL --feature <area> --step <name> --args '<json>' --expect '<path><op><value>'`; every answer is parsed, size-checked and left as evidence. Commands are literal: keep quotes and flags unchanged.
- State and independent views come from `ll sql` and `ll trace`. Restore anything you corrupted (`ll corrupt ... --restore`).
- One server per call: the client starts it and closes it; the check that the process exited is part of every result.

## Proof and skip reporting

- Capture the action (arguments, answer, exit status) and an independent view of the state it reads.
- Report an unreachable path with the attempted command and the unmet precondition. Do not report a skipped entry point as verified through a different path.
- A condition that cannot be produced honestly with the real server and this corpus is marked in the feature's Gotchas with the pytest that covers it (`tests/test_mcp_server.py`, `tests/test_reader_role.py`). Those tests are not run by this skill.

## Skills and features

- [Coverage and sources](./coverage-and-sources.md): the tools and instructions, `list_companies`, `list_concepts`, `search_documents`, `open_source`, links and context.
- [Figures](./figures.md): `get_figures`, restated values with original and latest, units and sign, periods, limits, size cap, and the source trace of a returned figure.
- [Insider trades](./insider-trades.md): `get_insider_trades`, joint owners counted once, amended rows, derivative rows, filters, totals, and the source trace of a returned trade.
- [Untrusted text and bad input](./untrusted-text-and-bad-input.md): instructions inside filings come back only in `quoted_*` fields; bad input gives short messages; limits.
- [Read-only and refusals](./read-only-and-refusals.md): refusal to start as a superuser, a writer, without a password or with a wrong one; writes refused even with read-only mode off; negative controls.
- [Filings](./filings.md): `list_filings` and `compare_filings`, on the corpus and on every pair of real reports against the originals.
- [Real data check](./real-data-check.md): strictly read-only comparison of the real database's answers with `data/raw`.

## Not mapped

- Registering the server with Claude Code or Codex (`claude mcp add`, `codex mcp add`): the agent's own configuration is out of scope. The server is started here the way those agents start it.
- Network transports: the server speaks stdio only.
- A query that runs past the 15 second statement timeout: not producible with this small corpus (`tests/test_mcp_server.py`, `tests/test_reader_role.py`).

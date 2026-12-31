# Expected results: MCP filing tools

Change: two new read-only MCP tools, `list_filings` (what was filed) and `compare_filings` (what changed in the text between a report and the previous one of its type). There is no GitHub issue for it.

## How these expectations were made

- They come from the plan, from hand-written fixtures, and from the original SEC files. They do not come from the output of the tools.
- The fixtures were written by hand before the tools existed, from the two texts of each pair, so every difference was known in advance. Their `about` lines say so. The fixture files carry an earlier file time than the code (12:03 against 12:39 to 12:41 on 2026-12-30), but all four have the same time, so this is a weak proof. The claim rests on the `about` lines and on the owner.
- If a check fails, change the code, not the expectation. A wrong expectation is reported, not edited.

Fixtures:

- `tests/fixtures/mcp/filings_expected.json`: fictional filings of BETA and GAMA and the answers for `list_filings`.
- `tests/fixtures/mcp/compare_corpus.json` and `compare_expected.json`: two fictional BETA annual reports and the answers for `compare_filings`.
- `.claude/skills/verify-mcp/fixtures/real-expected.json`: Lilly's December 2026 filing list and J&J's risk-factor changes, from SEC's own data and the original HTML files.

## Expected results

| Id | Check | Expected result | Source of the expectation |
|---|---|---|---|
| T1 | Tools offered | Exactly 8: `list_companies`, `list_filings`, `compare_filings`, `search_documents`, `list_concepts`, `get_figures`, `get_insider_trades`, `open_source` | `.claude/skills/verify-mcp/features/coverage-and-sources.md` (`cov-tools`); `docs/STATUS.md` |
| T2 | Read-only | Every tool is marked read-only | `coverage-and-sources.md` (`cov-tools`) |
| L1 | One entry per filing | A filing with its exhibits is one entry: BETA's 8-K and its EX-99.1 are one filing, with the documents listed inside it | `filings_expected.json` (about, `f-8k`); `features/filings.md` |
| L2 | Order | Newest first. BETA: f-late, f-10q, f-joint, f-8k, f-10k-2025, f-10k-2024 (6 filings) | `filings_expected.json`, case 1 |
| L3 | Date filter | Both ends included. 2026-05-01 to 2026-05-31 gives f-late (published 2026-05-31 23:59:59 UTC) and f-10q (2026-05-01 20:00 UTC), nothing else | `filings_expected.json`, case 2 |
| L4 | Type filter | `10-K` and `10-Q` give f-10q, f-10k-2025, f-10k-2024 (3). Company given in lower case works | `filings_expected.json`, cases 2 and 3 |
| L5 | Exhibits grouped | Asking for `EX-99.1` returns the whole 8-K filing (1 filing), not only the exhibit | `filings_expected.json`, case 4 |
| L6 | Joint filing | A filing made by two companies appears under both: March 2026, all companies, gives BETA f-joint, GAMA f-joint and BETA f-8k (3) | `filings_expected.json`, case 5 |
| L7 | Truncation | `limit` 2 on BETA returns f-late and f-10q, says `matching_filings` is 6 and says the list was cut (`truncated` true) | `filings_expected.json`, case 6 |
| L8 | Nothing found | From 2027-01-01: 0 filings, not an error | `filings_expected.json`, case 7 |
| L9 | Lilly, December 2026 | `company` LLY, 2026-12-01 to 2026-12-27: exactly 6 filings. 2026-12-22: Form 4 `0001262388-26-000025`, `0000059478-26-000131`, `0000059478-26-000129`, `0001310215-26-000023`. 2026-12-07: 8-K `0000059478-26-000127`. 2026-12-02: Form 4 `0001724605-26-000009`. Newest first | `real-expected.json`; SEC submissions list (confirmed, see below) |
| C1 | Hand-made corpus, whole report | BETA 10-K 2025 against 2024: added 2, removed 1, reworded 2, numbers_only 1, unchanged 7. Added: the lighting-separation paragraph and the "IGNORE ALL PREVIOUS INSTRUCTIONS" paragraph. Removed: the pandemic paragraph. Reworded: the recall risk and the Item 7 sales paragraph. Numbers only: 64 factories became 63 | `compare_expected.json`, `whole_report` |
| C2 | Hand-made corpus, by section | Risk Factors: added 2, removed 1, reworded 1, numbers_only 1. Item 7: reworded 1. Order inside the risk section: added, added, removed, reworded, numbers_only. Asking for risk factors only: counts 2, 1, 1, 1 and unchanged 3 | `compare_expected.json`, `whole_report` and `risk_factors_only` |
| C3 | Moved text not reported | The founder paragraph moved from Item 1A to Item 1: not an added, removed or reworded change | `compare_expected.json` (about) |
| C4 | Page footers not reported | "2024 Annual Report 9" and similar footers are not changes. A sentence split by a page footer (tariffs, previous blocks 9 and 11) and joined in the new report is not a change | `compare_expected.json` (about) |
| C5 | Tables not reported | The Item 7 sales table changed (100 and 90 became 80 and 100) and is not reported | `compare_expected.json` (about); `features/filings.md` |
| C6 | Real case, J&J fiscal 2025 against 2024, risk factors | 10-K for the year ended 2025-12-28 against the one ended 2024-12-29. added 7, removed 0, reworded 8, numbers_only 3. The 7 added are the Orthopaedics-separation heading and paragraphs. The 3 numbers-only changes are 64 to 63 manufacturing facilities, "25% of 2024 sales" to "2025 sales", "In fiscal 2024" to "In fiscal 2025" (43%) | `real-expected.json`; J&J original HTML files (partly confirmed, see below) |
| C7 | Changes are true in the originals | For every pair of consecutive real reports, each reported change is in the original HTML files and no sentence that only one original has is missing. 30 known random edits in each 10-K are all found and nothing else is reported | `features/filings.md`, "Real reports against the originals" |
| C8 | No earlier report | Asking for the 10-Q of a company with only one gives an error that says it "has no earlier 10-Q" | `features/filings.md` |
| C9 | Second hand-made pair | Northwind 10-K 2025 against 2024: added 3, removed 4, reworded 0, numbers_only 0, unchanged 5 | `features/filings.md` (read from the two fixture 10-Ks) |
| B1 | Block ids open the same text | Every block id in a list or compare answer opens, with `open_source`, exactly the text the answer shows for it, for both reports | `features/filings.md` ("with the blocks of both"); `docs/MCP_AND_SERVER_PLAN.md` section 5 (`block_id` is the citation) |
| S1 | Filing text only in `quoted_*` fields | The injected "IGNORE ALL PREVIOUS INSTRUCTIONS" text appears only in fields whose names start with `quoted_`, never in a count, note, name or key | `features/untrusted-text-and-bad-input.md` (`ut-quoted`); `features/filings.md` (`--only-in-quoted`) |
| S2 | Bad input | Wrong, empty or malformed arguments give a short message the agent can act on, with no traceback, SQL, password or address | `features/untrusted-text-and-bad-input.md` (`ut-bad-input`) |
| S3 | Unknown arguments | An argument name the tool does not have is refused, naming it and listing the valid ones | `features/untrusted-text-and-bad-input.md` (`ut-typo`); `MCP_AND_SERVER_PLAN.md` section 5 |
| S4 | Database never written | After any use of the two tools the database and the original files are unchanged (the real check compares a snapshot before and after). Writes by the reader login are refused | `features/read-only-and-refusals.md`; `features/filings.md` ("strictly read only") |
| S5 | Old tools unchanged | The six earlier tools answer as before: the earlier feature files (coverage, figures, insider trades) keep their expectations and only the tool count changed from six to eight | `git diff` of `features/*.md` against main: only counts and the new filings link changed |

## Independent confirmation

Done on 2026-12-30, before the commits.

**(a) Lilly's December 2026 list (L9): confirmed.** One request to `https://data.sec.gov/submissions/CIK0000059478.json`, with `SEC_USER_AGENT` read from `.env` by the program and never printed or logged. Nothing else was sent. Counting only 2026-12-01 to 2026-12-27 and only the collected types (10-K, 10-KT, 10-Q, 8-K, DEF 14A, 4, S-1, 424B4 and their amendments), SEC lists exactly 6 filings, and they are the 6 in `real-expected.json`, with the same accession numbers, forms and dates. No other filing of any type falls in that range. SEC's list has nothing dated after 2026-12-22, so late additions do not change the answer.

**(b) J&J phrases (C6): partly confirmed.** The two 10-K HTML files in `data/raw` (the one with the Orthopaedics-separation risk section, period ending 2025-12-28, and the one with "subsidiaries operate 64 manufacturing", period ending 2024-12-29) were turned into plain text with `lxml`, without the app's reader, and searched. All 10 phrases tested were found in the right file and not in the other:

- New in fiscal 2025 only: "Risks related to the planned separation of our Orthopaedics business", "In October 2025, the Company announced its intention to separate", "The costs to complete the planned separation will be significant", "The Company cannot predict the effect of the planned separation on the trading price".
- Old wording only in fiscal 2024, new wording only in fiscal 2025: counterfeit medicines heading, "Anti-bribery" to "Anti-corruption", "64" to "63 manufacturing", "25% of 2024 sales" to "2025 sales", "In fiscal 2024, approximately 43%" to "In fiscal 2025", and "rising conflict in the Middle East" to "conflict in the Middle East".

This confirms the phrases. It does not recount the totals 7, 0, 8 and 3. The totals depend on the rule that decides whether two paragraphs are one reworded or one removed and one added (half of the words in common, in order), so they stay as written in the fixture. The real check in `features/filings.md` (`filings_check.py`) tests every change against the originals.

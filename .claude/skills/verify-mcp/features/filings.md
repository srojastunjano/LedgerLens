# Filings: what was filed, and what changed

`list_filings` lists filings newest first, one entry per filing with its exhibits. `compare_filings` gives the paragraphs and headings added, removed or reworded between a report and the previous one of its type, with the blocks of both. Text that only moved, page footers and tables are not reported.

## Driving it with mc

Preconditions: SKILL.md Launch done, `ll doctor` passes.

- **List.** `mc call list_filings --feature filings --step list --args '{"company":"NWID"}' --expect 'matching_filings==7' --expect 'filings.0.form==4/A' --expect 'filings.0.published_at==2026-03-22' --expect 'filings.6.published_at==2025-02-20'`.
- **Compare.** `mc call compare_filings --feature filings --step compare --args '{"company":"NWID"}' --expect 'report.document_id==2' --expect 'previous_report.document_id==1' --expect 'counts=={"added":3,"removed":4,"reworded":0,"numbers_only":0,"unchanged":5}' --only-in-quoted 'IGNORE ALL PREVIOUS'`. Independent view: `diff` of the texts of `nwid-10k-2024.xhtml` and `nwid-10k-2025.xhtml` in the fixtures of `verify-ledgerlens` shows the same three new and four missing paragraphs.
- **No previous report.** `mc call compare_filings --feature filings --step first --args '{"company":"KSTR","doc_type":"10-Q"}' --error 'has no earlier 10-Q'`.

## Real reports against the originals

`.venv/bin/python .claude/skills/verify-mcp/scripts/filings_check.py` (about 5 minutes, strictly read only, needs no run). It must end `RESULT: PASS`. It checks:

1. the answers in `fixtures/real-expected.json`, written before the tools existed: SEC's own list of Lilly's December 2026 filings, and J&J's risk factors for fiscal 2025 against 2024;
2. every pair of consecutive reports: each reported change is true in the original HTML files, and no sentence that only one original has is missing from the changes;
3. 30 known random edits in each 10-K: all found, nothing else.

`--show` prints each change or sentence that failed. It can fail: `--raw <empty folder>` ends `RESULT: FAIL`.

## Gotchas

- Never edit the expected files to fit the code. A new filing dated 2026-12-01 to 2026-12-27 that SEC adds late would be a real reason; note it there.
- The check reads the originals without the app's reader. Text beside a table and page numbers such as `B-2` in the middle of a sentence once made it report errors that were its own: look at the original before blaming the tool.
- Whether two paragraphs are one, reworded, or one removed and one added is a threshold (half of the words in common, in order). Both answers show the true text of both reports.
- A comparison stops after 10 s of CPU time, and a paragraph of more than 3,000 words is refused, before any matching, only when it would have to be compared word by word with another one (the longest real one has 1,220); a long paragraph that is identical in both reports or has no similar one is not refused: the error says the reports are too long or too different and suggests `search_documents`. Not reported, and said in the answer: text that only moved, a copy removed or added while the same text still stands elsewhere, short lines repeated with a rising number (page footers), tables. `partly_in_previous_report` and `partly_in_report` mark an added or removed paragraph of which a whole sentence of 8 or more words stands in the other report.
- An EX-13 in the same filing as a compared report (some 10-K keep their MD&A and statements there) is not compared: the answer lists it in `exhibits_not_compared` and the `warning` says how to compare two of them (`document_id` and `previous_document_id`). Amendments of the same type published after the previous report are listed in `amendments_not_compared`. An edit longer than 400 characters is cut and has `quoted_edit_cut` true. Tables are not compared, but `search_documents` finds their text.
- `filings_check.py` keeps its read-only connection in autocommit, because the server ends a transaction left open for 60 s, and when it fails it prints the exception and the exception that caused it.

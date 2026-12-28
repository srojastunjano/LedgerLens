# EX-13 verification map

One run, one company with an EX-13 (IBM), driven in this order. The launch, doctor, evidence, cleanup and safety rules are in `../SKILL.md` and `verify-ledgerlens`.

| File | Covers |
| --- | --- |
| `discover.md` | the EX-13 queued with its 10-K under the same `filing_ref`, nothing twice, then the download |
| `missing-10k.md` | 10-K original absent or damaged: the EX-13 is reported, left alone, read later; the same with `process --redo` |
| `figures.md` | figures stored from the EX-13, their periods and units taken from the 10-K, source trace and negative control |
| `search.md` | `index` and `search` find a passage of the EX-13 and it traces |
| `mcp.md` | `search_documents`, `open_source` and `get_figures` of the MCP server on the EX-13 |
| `no-ex13.md` | a company whose 10-K has no EX-13 is unaffected |

Every command assumes `RUN` and `ll` are defined as in `../SKILL.md`. Ids differ per run: select them with `ll sql`.

---
name: verify-now
description: Answer "what is built in LedgerLens right now, and does it work?". Finds the features that exist (CLI commands and MCP tools, read from the code), runs a short check of each in a throwaway database and reports PASS, FAIL or NOT CHECKED with the reason and the evidence. Use for a status check, before a release, or after merging several changes. For one changed area use its own verify-* skill, which goes deeper.
---

# What is built, and does it work?

From the repo root, with the database container running and the search model cached:

```
.venv/bin/python .claude/skills/verify-now/scripts/now.py          # offline, about 2 minutes
.venv/bin/python .claude/skills/verify-now/scripts/now.py --sec    # also watch, discover, download (about 30 SEC requests)
```

It prints one line per feature and writes `data/verify-evidence/<run id>/summary.md` (git-ignored): date, commit, result and a link to the proof of each. Exit 0: nothing failed. Exit 1: something failed.

- The features come from the code: the commands of `python -m ledgerlens --help` and the tools the MCP server lists. One without an entry in `CHECKS` is reported as NOT CHECKED, "no check written": when you add a feature, add its check there.
- The steps are the shared helpers of `verify-ledgerlens` and `verify-mcp`, in their own throwaway database, which is removed at the end. The evidence stays.
- A check is one real use with one expected result. The `verify-*` skill of each area holds the full journeys.
- `watch`, `discover` and `download` need the real SEC, so without `--sec` they are NOT CHECKED.
- Before quoting evidence anywhere: `ll_verify.py scan data/verify-evidence/<run id>`.

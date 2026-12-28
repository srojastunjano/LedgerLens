---
name: verify-pr
description: Decide whether a LedgerLens pull request has been tested enough to merge. Six gates with fixed thresholds (tests twice and ruff, coverage of the changed lines, planted bugs that the tests must catch, journey evidence from the other verify-* skills, independent review, scan/clean/no conflicts) and one `verdict` that says ENOUGH or NOT ENOUGH for the exact code to merge. Use before merging a PR, when asked "is this tested enough?", or after a fix round.
---

# Is this PR tested enough?

`scripts/pr_gate.py` (stdlib only) checks six gates and prints one verdict. It does not run the journeys or the review: those come from the other `verify-*` skills and from a reviewer; the gate reads what they left.

Use it when a PR is ready to be judged: before merge, and again after every fix.

## The gates

| Gate | Passes when |
| --- | --- |
| G1 | the full pytest suite passes twice in a row (0 failed, 0 skipped, 0 errors) and `ruff check src tests` is clean |
| G2 | at least 90% of the added or changed executable Python lines under `src/` (`git diff base...HEAD`) are run by the tests; uncovered lines are listed |
| G3 | at least 15 planted single-change bugs in the changed code, at least one in every changed `src` file and in `LedgerLens.command` when changed; every one makes at least one test fail (a bug in an `.html` file may instead make a `verify-web` journey fail, see below), or is written down as equivalent with the reason |
| G4 | every required journey has evidence with no FAIL outside the listed negative controls, every listed control run and failing, expected exit codes and `real data unchanged: YES`, run after the last commit that changed the tested code |
| G5 | the independent review has 0 open blocker or major findings |
| G6 | `ll scan .claude/skills docs` is clean, the tested paths have no uncommitted changes, and the branch merges into the base without conflicts |

Tested code = `src`, `tests`, `LedgerLens.command`, `pyproject.toml`. G1, G2, G3 and G5 are stored with a fingerprint of those (git tree/blob hashes). A result with another fingerprint counts as missing: a code or test change means running them again, a skill-only or docs-only commit does not. G4 and G6 are checked at the moment of the verdict.

## Stop rule

Testing is enough when `verdict` prints `ENOUGH` (exit 0) on the exact code to be merged: the commit it names is the PR's head. Until then, fix what the failing gates list and run them again. At most 3 fix rounds; then stop and ask the user.

Never make a gate pass by weakening it: no lowered threshold, no removed bug or journey, no `equivalent` without a real reason, no `expected_fail` for a check that was meant to pass.

## The PR's data file

`<gate id>.json` in this folder (`--data` overrides), one per PR:

```
{
 "journeys": {"fweb": ["web/add", "web/control"], "fex13": ["figures", "mcp"], "REALCHECK": ["real-check"]},
 "expected_fail": ["fex13/figures/trace-corrupted"],
 "bugs": [{"id": "short-name", "file": "src/...", "old": "exact text, once in the file", "new": "text"}]
}
```

- `journeys`: run id, then the journeys this PR requires of that run. A journey is the folder inside `data/verify-evidence/<run id>/`; choose them from what the PR changes. Use the run ids of the file when driving (`ll launch --skill <skill> --run fex13`). An id that exists already cannot be launched again: after a new code commit use a new id and change it here. `mc real-check` makes its own id (`realmcp<timestamp>`): write it where the file says `REALCHECK`, both times it is run again.
- `expected_fail`: every negative control, as `<run id>/<journey>/<step>`. Each step of that name must contain a FAIL, one that is missing fails the gate, and FAIL anywhere else fails it. (The web `control` journey reports its controls as PASS lines and needs no entry.)
- `bugs`: realistic faults. `old` must be in code the PR changed. Add `"equivalent": "<why no test can tell>"` only for a change that cannot alter behaviour.

What G4 reads: for a `verify-web` journey the latest `NN-result.txt`; for other journeys every `NN-<step>.txt` (lines starting `FAIL` or `RESULT: FAIL`) and the exit codes in `log.jsonl` (non-zero is fine only with `PASS  exit code ...`); `real-unchanged.txt` (the real-database check of `verify-mcp` has none: its `PASS  real data unchanged` line). When the run started is `launched` in `run.json`.

So, when driving a run for G4:

- Use the step names of the feature files, exactly. Where a file says to trace or call again after a restore, give it a new name (`trace-restored`): a name in `expected_fail` must fail every time it appears.
- `verify-search` names no step for the trace of the tampered original: call it `trace-tampered`.
- A step the feature file expects to exit non-zero without a FAIL needs `--expect-exit N` on its `ll run`: `verify-download` `repair-wrong-dir` (2); `verify-processing` `process-fail`, `redo-unreadable`, `redo-unreadable-again` and `redo-missing` (1).
- A step that failed by a mistake of the driver stays in the evidence and fails the gate: run that skill again under a new id.

## A bug in the page (`.html`)

pytest cannot run the JavaScript of `web.html`, so such a bug may be caught by a journey of `verify-web` instead. Only `.html` files; every other bug needs a failing test. The bug says which journey, which of its checks, and two runs:

```
{"id": "...", "file": "src/ledgerlens/web.html", "old": "...", "new": "...",
 "web": {"journey": "delete", "check": "Escape: no DELETE request was sent", "with_bug": "page1esc", "without": "page1"}}
```

G3 accepts the catch only when the tests did not catch the bug and all of this holds: run `with_bug` served exactly the committed page with this one change (the journey's result records `page sha256`), its latest result has `FAIL  <check>`, and its real data is unchanged; run `without` served exactly the committed page, has `PASS  <check>`, and passes G4's rules for that journey. So any change to the page makes the evidence stale. Pick a check that fails because of the bug, not one that fails as a side effect or by timing, and read the FAIL line.

Make the evidence in a copy of the commit outside the checkout (never edit the checkout's page), from the repo root, with the user's page answering on 8082 and one SEC run at a time (`verify-web` SKILL.md):

```
REPO=$PWD; C=$(mktemp -d)
git archive HEAD | tar x -C $C
cp -R .claude/skills/. $C/.claude/skills/        # only if the skills have uncommitted changes
ln -s $REPO/.venv $C/.venv; ln -s $REPO/.env $C/.env; mkdir -p $C/data; ln -s $REPO/data/models $C/data/models
cd $C
export PYTHONPATH=$C/src RAW_DIR=$REPO/data/raw HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
.venv/bin/python -c "import ledgerlens; print(ledgerlens.__file__)"    # must be inside $C
```

`PYTHONPATH` makes the copy's code the one that runs; `RAW_DIR` makes `cleanup` compare the real originals, not the copy's empty folder (every app process of a run still gets its scratch folder). In the copy, for each run id: `ll launch --skill verify-web`, `wb start`, `wb journey add`, `wb journey delete` (about 4 minutes in all), `wb stop`, `ll cleanup`. Plant one bug by editing `$C/src/ledgerlens/web.html` before its run, and restore it (`git -C $REPO show HEAD:src/ledgerlens/web.html > $C/src/ledgerlens/web.html`) for the `without` run. Then copy `$C/data/verify-evidence/<run id>` into the checkout's `data/verify-evidence/`, and remove `$C` (it holds only links to `.venv`, `.env` and the models: `rm -rf` removes the links, not what they point to).

## Run

From the repo root, with the database container running (tests make their own throwaway databases):

```
g() { .venv/bin/python .claude/skills/verify-pr/scripts/pr_gate.py --gate pr1 "$@"; }
g g1        # about 3 minutes
g g2        # about 1 minute
g g3        # about 25 minutes for 53 bugs, after the evidence of the page bugs; --jobs N (default 4)
g g5 findings.json
g g4        # optional: look at G4 alone; `g g6` likewise
g verdict
```

`--base` is `origin/main` by default.

G5 input, written from the reviewer's report (`status`: `open`, `fixed`, or `rejected` with a `reason`; `severity`: `blocker`, `major`, `minor`, `nit`):

```
{"reviewed_commit": "<sha>", "findings": [{"severity": "major", "status": "fixed", "title": "..."}]}
```

The result takes the fingerprint of `reviewed_commit`, so a review of older code counts as missing.

Results are in `data/verify-evidence/<gate id>/gate/` (git-ignored): `gN.json`, `gN.txt` (G2: uncovered lines; G3: survivors with file, line and change, and the failing test for every caught bug), `verdict.txt`.

## What G1-G3 touch

They never run on the checkout. Each makes a copy of `HEAD` in a temporary folder (`git archive`), puts its `src` first on `PYTHONPATH` and refuses to go on unless that copy is what gets imported; G3 also checks that the unchanged suite passes before and after and that a broken package makes it fail. `.env` is not copied, `SEC_USER_AGENT` is removed (no SEC request is possible through the app's client), and `DATABASE_URL` names a database that does not exist on the project's server, so only the tests' own throwaway databases are used. `data/models` is linked in so no test is skipped. G2 installs `coverage` into a temporary folder, not into `.venv` (needs PyPI).

Commit before running: the gates test `HEAD`, and G6 fails on uncommitted tested files.

## Limits

- G2 measures Python only. `web.html` and `LedgerLens.command` are covered by G3 (planted bugs) and G4 (journeys).
- pytest does not run the page's JavaScript: a planted bug in `web.html` is caught by a test that checks the page's text, or by a `verify-web` journey. The evidence of a journey is tied to the page only: if the journey or `web.py` changes, make it again.
- A bug counts as caught only when a test fails in the suite and again on its own with the bug planted. A test that passes on its own is listed as flaky in `g3.txt` and deselected for that bug; report it. `g3.txt` names the test behind each catch: if it has nothing to do with the bug, look.

## Clean up

The temporary copies, coverage install and their throwaway databases go away by themselves. After a killed run: `pgrep -fl pr-gate-` (stop only your own), remove leftover `pr-gate-*` folders in `$TMPDIR`, and list leftover test databases with `docker exec ledgerlens-db psql -U ledgerlens -d postgres -Atc "SELECT datname FROM pg_database WHERE datname LIKE 'ledgerlens_test_%'"` (drop one only when no test run of anyone is using it). Keep `data/verify-evidence/<gate id>/`. Run `ll scan data/verify-evidence/<gate id> .claude/skills` before quoting the logs anywhere.

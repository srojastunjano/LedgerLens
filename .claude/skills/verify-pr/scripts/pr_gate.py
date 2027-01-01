#!/usr/bin/env python3
"""The benchmark that says when testing a PR is enough (gates G1 to G6 without G3, see ../SKILL.md).

    .venv/bin/python .claude/skills/verify-pr/scripts/pr_gate.py --gate ID <command>

Commands: g1, g2, g4, g5 FILE, g6, verdict. Tests run on a throwaway copy of the commit
HEAD points at, never on the checkout. Results: data/verify-evidence/<gate id>/gate/.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

SKILL = Path(__file__).resolve().parents[1]
ROOT = SKILL.parents[2]
PY = ROOT / ".venv/bin/python"
EVIDENCE = ROOT / "data/verify-evidence"
TESTED = ["src", "tests", "LedgerLens.command", "pyproject.toml"]
MIN_COVERAGE = 90
DEFAULT_DB = "postgresql://ledgerlens:ledgerlens@localhost:5433/ledgerlens"


def run(cmd, cwd=ROOT, env=None, timeout=900) -> tuple[int, str]:
    """(exit code, output). On timeout the whole process group is stopped; code -1."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, start_new_session=True)
    try:
        out = p.communicate(timeout=timeout)[0]
        return p.returncode, out
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGINT)  # lets pytest drop its throwaway database
        try:
            out = p.communicate(timeout=30)[0]
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out = p.communicate()[0]
        return -1, out + f"\ntimed out after {timeout}s"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True,
                          text=True).stdout


def head() -> str:
    return git("rev-parse", "HEAD").strip()


def fingerprint(commit: str) -> str:
    hashes = git("rev-parse", *(f"{commit}:{p}" for p in TESTED))
    return hashlib.sha256(hashes.encode()).hexdigest()[:16]


def changed_lines(base: str, commit: str) -> dict[str, set[int]]:
    """Added or changed line numbers per file that still exists."""
    lines, name = {}, None
    for row in git("diff", "-U0", "--no-color", f"{base}...{commit}", "--", *TESTED).splitlines():
        if row.startswith("+++ "):
            name = row[6:] if row.startswith("+++ b/") else None
        elif name and (m := re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", row)):
            start, count = int(m[1]), int(m[2] if m[2] is not None else 1)
            lines.setdefault(name, set()).update(range(start, start + count))
    return lines


def database_url() -> str:
    """The server of the project's database, but a database name that does not exist: tests make
    their own databases there, and nothing can reach the real one by accident."""
    url = os.environ.get("DATABASE_URL")
    env_file = ROOT / ".env"
    if not url and env_file.exists():
        found = re.search(r"(?m)^DATABASE_URL=[\"']?([^\"'\n]+)", env_file.read_text())
        url = found[1] if found else None
    return urlsplit(url or DEFAULT_DB)._replace(path="/ledgerlens_gate_absent").geturl()


@contextmanager
def copy_of(commit: str, extra_path: str = ""):
    """(folder, environment) of a fresh copy of `commit` whose code is the one imported."""
    with tempfile.TemporaryDirectory(prefix="pr-gate-") as tmp:
        folder = Path(tmp).resolve() / "copy"
        git("archive", "-o", f"{tmp}/copy.tar", commit)
        with tarfile.open(f"{tmp}/copy.tar") as tar:
            tar.extractall(folder, filter="data")
        (folder / "data").mkdir(exist_ok=True)
        if (ROOT / "data/models").is_dir():  # without the embedding model tests would be skipped
            (folder / "data/models").symlink_to(ROOT / "data/models")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("LEDGERLENS_", "PG", "SEC_USER_AGENT", "RAW_DIR"))}
        paths = os.pathsep.join(filter(None, [str(folder / "src"), extra_path]))
        env |= {"DATABASE_URL": database_url(), "PYTHONPATH": paths,
                "PYTHONDONTWRITEBYTECODE": "1", "HF_HUB_OFFLINE": "1"}
        proof = "import ledgerlens; print(ledgerlens.__file__)"
        code, out = run([str(PY), "-c", proof], folder, env)
        if code or not out.strip().startswith(str(folder)):
            raise SystemExit(f"the copy is not what gets imported: {out.strip()}")
        yield folder, env


def pytest(folder, env, *args, timeout=900) -> tuple[int, str]:
    command = [str(PY), "-m", "pytest", "-q", "-p", "no:cacheprovider", *args]
    return run(command, folder, env, timeout)


def store(a, gate: str, ok: bool, line: str, log: list[str], commit: str) -> bool:
    a.dir.mkdir(parents=True, exist_ok=True)
    result = {"ok": ok, "line": line, "commit": commit, "fingerprint": fingerprint(commit)}
    (a.dir / f"{gate}.json").write_text(json.dumps(result, indent=1) + "\n")
    text = "\n".join(log).replace(str(Path.home()), "~")
    (a.dir / f"{gate}.txt").write_text(text + "\n")
    print(f"{gate.upper()} {'PASS' if ok else 'FAIL'}  {line}")
    print(f"log: {a.dir.relative_to(ROOT)}/{gate}.txt")
    return ok


# ---------------------------------------------------------------- G1 tests twice, ruff

def g1(a) -> bool:
    commit, ok, parts, log = head(), True, [], []
    with copy_of(commit) as (folder, env):
        for n in (1, 2):
            junit = folder.parent / f"junit{n}.xml"
            code, out = pytest(folder, env, "-rs", f"--junitxml={junit}")
            suite = ET.parse(junit).getroot().find("testsuite") if junit.exists() else None
            got = {k: int(suite.get(k)) for k in ("tests", "failures", "errors", "skipped")} \
                if suite is not None else {}
            good = code == 0 and bool(got.get("tests")) \
                and not (got["failures"] or got["errors"] or got["skipped"])
            ok &= good
            parts.append(f"run {n}: exit {code}, {got}")
            log += [f"--- pytest run {n}", out]
        code, out = run([str(PY), "-m", "ruff", "check", "--no-cache", "src", "tests"], folder, env)
        ok &= code == 0
        parts.append(f"ruff exit {code}")
        log += ["--- ruff", out]
    return store(a, "g1", ok, "; ".join(parts), log, commit)


# ---------------------------------------------------------------- G2 coverage of changed lines

def g2(a) -> bool:
    commit = head()
    changed = {f: n for f, n in changed_lines(a.base, commit).items()
               if f.startswith("src/") and f.endswith(".py")}
    with tempfile.TemporaryDirectory(prefix="pr-gate-cov-") as tools:
        code, out = run([str(PY), "-m", "pip", "install", "--quiet", "--target", tools,
                         "coverage>=7.10"])
        if code:
            return store(a, "g2", False, "coverage could not be installed", [out], commit)
        # A .pth file is read only in a site folder, not in one on PYTHONPATH: without this the
        # processes the tests start (the MCP server) never start coverage and show as not run.
        (Path(tools) / "sitecustomize.py").write_text(f"import site\nsite.addsitedir({tools!r})\n")
        with copy_of(commit, extra_path=tools) as (folder, env):
            rc, report = folder.parent / "coveragerc", folder.parent / "coverage.json"
            rc.write_text(f"[run]\nsource = {folder}/src/ledgerlens\nparallel = true\n"
                          f"patch = subprocess\ndata_file = {folder.parent}/.coverage\n")
            cov = [str(PY), "-m", "coverage"]
            code, out = run([*cov, "run", f"--rcfile={rc}", "-m", "pytest", "-q", "-p",
                             "no:cacheprovider"], folder, env)
            run([*cov, "combine", f"--rcfile={rc}"], folder, env)
            _, more = run([*cov, "json", f"--rcfile={rc}", "-o", str(report)], folder, env)
            if not report.exists():
                return store(a, "g2", False, "no coverage report", [out, more], commit)
            files = {str(Path(k).resolve().relative_to(folder)) if Path(k).is_absolute() else k: v
                     for k, v in json.loads(report.read_text())["files"].items()}
            total = covered = 0
            uncovered, absent = [], []
            for name, numbers in sorted(changed.items()):
                if name not in files:
                    absent.append(name)
                    continue
                ran = numbers & set(files[name]["executed_lines"])
                missed = numbers & set(files[name]["missing_lines"])
                total += len(ran) + len(missed)
                covered += len(ran)
                source = (folder / name).read_text().splitlines()
                uncovered += [f"{name}:{n}: {source[n - 1].strip()}" for n in sorted(missed)]
    percent = 100 * covered / total if total else 100.0
    ok = code == 0 and not absent and percent >= MIN_COVERAGE
    line = (f"{covered}/{total} changed executable lines run = {percent:.1f}% "
            f"(need {MIN_COVERAGE}%); {len(uncovered)} uncovered; pytest exit {code}"
            + (f"; not measured: {absent}" if absent else ""))
    return store(a, "g2", ok, line, [line, "--- uncovered", *uncovered, "--- pytest", out], commit)


# ---------------------------------------------------------------- G4 journey evidence

def steps(folder: Path, step: str = "*") -> list[Path]:
    """The numbered evidence files `NN-<step>.txt` of a journey, oldest first."""
    return sorted(folder.glob(f"[0-9]*-{step}.txt"), key=lambda p: int(p.name.split("-")[0]))


def journey_problems(run_id: str, name: str, expected_fail: list, since: float) -> list[str]:
    files = steps(EVIDENCE / run_id / name)
    if not files:
        return ["no evidence"]
    problems = []
    failed = re.compile(r"(?m)^(?:FAIL\b|RESULT: FAIL)")
    results = [p for p in files if p.name.endswith("-result.txt")]
    if results:  # a verify-web journey: the latest result is the verdict
        text = results[-1].read_text()
        summary = re.findall(r"(?m)^RESULT: (\d+) PASS, (\d+) FAIL", text)
        if not summary or summary[-1][0] == "0" or summary[-1][1] != "0" or failed.search(text):
            problems.append(f"{results[-1].name} is not all PASS")
    else:  # steps of ll_verify, mcp_check or web control: every one counts
        log = EVIDENCE / run_id / "log.jsonl"
        codes = {Path(e["file"]).name: e["exit_code"]
                 for e in map(json.loads, log.read_text().splitlines())
                 if e["feature"] == name and "exit_code" in e} if log.exists() else {}
        prefix, seen = f"{run_id}/{name}/", set()
        controls = {e.removeprefix(prefix) for e in expected_fail if e.startswith(prefix)}
        proofs = 0
        for p in files:
            text, step = p.read_text(), p.stem.split("-", 1)[1]
            passed = re.search(r"(?m)^(?:PASS\b|RESULT: PASS)", text)
            proofs += bool(passed) or codes.get(p.name) == 0
            seen.add(step)
            if step in controls:  # a negative control: it has to fail
                if not failed.search(text):
                    problems.append(f"{p.name}: the negative control did not fail")
            elif failed.search(text):
                problems.append(f"{p.name} has a FAIL")
            elif codes.get(p.name, 0) != 0 and not re.search(r"(?m)^PASS  exit code", text):
                problems.append(f"{p.name}: exit code {codes[p.name]}")
        if not proofs:
            problems.append("no PASS line and no exit code 0")
        problems += [f"negative control not run: {step}" for step in sorted(controls - seen)]
    run_dir = EVIDENCE / run_id
    unchanged = run_dir / "real-unchanged.txt"
    if unchanged.exists() or (run_dir / "run.json").exists():
        real = unchanged.exists() and unchanged.read_text().startswith("real data unchanged: YES")
    else:  # the read-only check of the real database has no run of its own
        real = any(re.search(r"(?m)^PASS  real data unchanged", p.read_text()) for p in files)
    if not real:
        problems.append("no `real data unchanged: YES`")
    if (run_dir / "run.json").exists():
        launched = json.loads((run_dir / "run.json").read_text())["launched"]
        ran = datetime.fromisoformat(launched).timestamp()
    else:
        ran = min(p.stat().st_mtime for p in files)
    if ran < since:
        problems.append("run before the last commit that changed the tested code")
    return problems


def g4(a) -> tuple[bool, str, list[str]]:
    data = json.loads(a.data.read_text()) if a.data.exists() else {}
    journeys = [(run_id, name) for run_id, names in (data.get("journeys") or {}).items()
                for name in names]
    expected = data.get("expected_fail", [])
    since = int(git("log", "-1", "--format=%ct", "--", *TESTED))
    bad = []
    for run_id, name in journeys:
        if found := journey_problems(run_id, name, expected, since):
            bad.append(f"{run_id}/{name}: {'; '.join(found)}")
    line = f"{len(journeys) - len(bad)}/{len(journeys)} required journeys have good evidence"
    required = {f"{run_id}/{name}" for run_id, name in journeys}
    stray = [e for e in expected if e.rsplit("/", 1)[0] not in required]
    bad += [f"expected_fail names no required journey: {e}" for e in stray]
    return bool(journeys) and not bad, line, bad


# ---------------------------------------------------------------- G5 review, G6 hygiene

def g5(a) -> bool:
    review = json.loads(a.findings.read_text())
    commit = git("rev-parse", review["reviewed_commit"] + "^{commit}").strip()
    open_, log = 0, []
    for f in review["findings"]:
        severity, status = f["severity"], f["status"]
        known = severity in ("blocker", "major", "minor", "nit") \
            and status in ("open", "fixed", "rejected")
        if not known or (status == "rejected" and not f.get("reason")):
            raise SystemExit(f"bad finding (severity/status, `rejected` needs a reason): {f}")
        open_ += status == "open" and severity in ("blocker", "major")
        log.append(f"{severity} {status}: {f['title']} {f.get('reason', '')}")
    line = f"{open_} open blocker/major of {len(log)} findings, reviewed {commit[:7]}"
    return store(a, "g5", not open_, line, [line, *log], commit)


def g6(a) -> tuple[bool, str, list[str]]:
    scan_code, scan = run([str(PY), ".claude/skills/verify-ledgerlens/scripts/ll_verify.py",
                           "scan", ".claude/skills", "docs"])
    dirty = git("status", "--porcelain", "--", *TESTED).strip()
    fetch_code = 0
    if a.base.startswith("origin/"):
        fetch_code, _ = run(["git", "fetch", "--quiet", "origin", a.base.removeprefix("origin/")])
    merge_code, merge = run(["git", "merge-tree", "--write-tree", "HEAD", a.base])
    ok = not (scan_code or dirty or fetch_code or merge_code)
    merges = not (fetch_code or merge_code)
    line = (f"scan {'clean' if not scan_code else 'FOUND'}; "
            f"tested paths {'committed' if not dirty else 'HAVE UNCOMMITTED CHANGES'}; "
            f"{'no conflicts with' if merges else 'CANNOT MERGE with'} {a.base}")
    log = ([scan.strip()] if scan_code else []) + ([dirty] if dirty else []) \
        + ([merge.strip()] if merge_code else [])
    return ok, line, log


# ---------------------------------------------------------------- verdict

def verdict(a) -> bool:
    commit = head()
    mark, lines, ok = fingerprint(commit), [], True
    for gate in ("g1", "g2", "g4", "g5", "g6"):
        if gate in ("g4", "g6"):  # cheap: checked now, never from a stored result
            good, line, log = {"g4": g4, "g6": g6}[gate](a)
            line = "; ".join([line, *log])
        else:
            path = a.dir / f"{gate}.json"
            stored = json.loads(path.read_text()) if path.exists() else None
            if stored is None:
                good, line = False, "missing: not run"
            elif stored["fingerprint"] != mark:
                good, line = False, f"missing: run on other code ({stored['commit'][:7]})"
            else:
                good, line = stored["ok"], stored["line"]
        ok &= good
        lines.append(f"{gate.upper()} {'PASS' if good else 'FAIL'}  {line}")
    lines.append(f"{'ENOUGH' if ok else 'NOT ENOUGH'}  commit {commit[:7]}, fingerprint {mark}")
    a.dir.mkdir(parents=True, exist_ok=True)
    (a.dir / "verdict.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return ok


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--gate", required=True, help="gate id, the folder the results go to")
    p.add_argument("--base", default="origin/main")
    p.add_argument("--data", type=Path, help="journeys; default <skill>/<gate id>.json")
    p.add_argument("command", choices=["g1", "g2", "g4", "g5", "g6", "verdict"])
    p.add_argument("findings", type=Path, nargs="?", help="g5: the review's findings file")
    a = p.parse_args()
    if not re.fullmatch(r"[a-z0-9]{1,30}", a.gate):
        p.error("--gate must match [a-z0-9]{1,30}")
    if a.command == "g5" and not a.findings:
        p.error("g5 needs the findings file")
    a.data = a.data or SKILL / f"{a.gate}.json"
    a.dir = EVIDENCE / a.gate / "gate"
    if a.command in ("g4", "g6"):
        ok, line, log = {"g4": g4, "g6": g6}[a.command](a)
        print("\n".join([f"{a.command.upper()} {'PASS' if ok else 'FAIL'}  {line}", *log]))
    else:
        ok = {"g1": g1, "g2": g2, "g5": g5, "verdict": verdict}[a.command](a)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.exit(main())

#!/usr/bin/env python3
"""What is built right now, and does it work? See SKILL.md of verify-now."""

import argparse
import asyncio
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
LL = ".claude/skills/verify-ledgerlens/scripts/ll_verify.py"
MC = ".claude/skills/verify-mcp/scripts/mcp_check.py"
SEC = ("command watch", "command discover", "command download")


def cli(*args, expect):
    return ["ll", "run", *("--expect-exit", "0", "--expect", expect, "--", *args)]


def tool(name, args, *expect):
    return ["mc", "call", name, "--args", args, *(x for e in expect for x in ("--expect", e))]


# Every feature and its check, in the order they must run. The fixture filings are described in
# verify-ledgerlens/fixtures: document 1 is a 10-K of 2024 and 2 the one of 2025, of NWID.
CHECKS = {
    "command process": cli("process", expect="8 documents, 138 blocks, 100 figures, 10 trades"),
    "command index": cli("index", expect="8 documents, 18 passages"),
    "command search": cli("search", "ransom", "--limit", "1", expect="10k-2024.htm#risk-cyber"),
    "command setup-reader": ["ll", "reader-setup"],
    "command mcp": ["mc", "tools"],
    "command setup": ["pytest", "tests/test_http_server.py", "-k", "setup"],
    "command setup-access": ["pytest", "tests/test_http_server.py", "-k", "key or login"],
    "command keys": ["pytest", "tests/test_http_server.py", "-k", "key or limit"],
    "command serve": ["pytest", "tests/test_http_server.py"],
    "command web": ["pytest", "tests/test_web.py"],
    "tool list_companies": tool("list_companies", "{}", "companies#=2"),
    "tool list_filings": tool("list_filings", '{"company": "NWID"}', "filings.0?"),
    "tool compare_filings": tool("compare_filings", '{"company": "NWID"}', "counts.added==3"),
    "tool search_documents": tool(
        "search_documents", '{"query": "ransom"}', "results.0.quoted_text~=ransom"
    ),
    "tool list_concepts": tool("list_concepts", '{"company": "NWID"}', "concepts.0?"),
    "tool get_figures": tool(
        "get_figures",
        '{"company": "NWID", "concept": "us-gaap:Revenues", "period": "annual"}',
        "figures.0.value==1500000",
    ),
    "tool get_insider_trades": tool("get_insider_trades", '{"company": "NWID"}', "trades.0?"),
    "tool open_source": tool("open_source", '{"block_id": 1}', "link?"),
    "command watch": cli("watch", "add", "SPCX", "--years", "1", expect="watching SPACE"),
    "command discover": cli("discover", expect="queued"),
    "command download": cli("download", "--limit", "3", expect="downloaded 3 documents"),
}


def features() -> list[str]:
    usage = subprocess.run(
        [sys.executable, "-m", "ledgerlens", "--help"], cwd=ROOT, capture_output=True, text=True
    ).stdout
    commands = re.search(r"\{([\w,-]+)\}", usage)[1].split(",")
    from ledgerlens.mcp_server import mcp

    tools = asyncio.run(mcp.list_tools())
    return [f"command {c}" for c in commands] + [f"tool {t.name}" for t in tools]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sec", action="store_true", help="also check what needs the SEC")
    sec = parser.parse_args().sec
    run = f"now{datetime.now(UTC):%m%d%H%M%S}"
    evidence = ROOT / "data/verify-evidence" / run

    def step(name: str, command: list[str]) -> tuple[bool, str]:
        slug = re.sub(r"\W+", "-", name)
        kind, *args = command
        if kind == "pytest":
            line = [sys.executable, "-m", "pytest", "-q", *args]
        else:
            where = ["--feature", "now", "--step", slug]
            at = args.index("--") if "--" in args else len(args)  # before the app's arguments
            line = [sys.executable, LL if kind == "ll" else MC, "--run", run]
            line += [*args[:at], *where, *args[at:]]
        done = subprocess.run(line, cwd=ROOT, capture_output=True, text=True)
        if kind == "pytest":
            (evidence / "now").mkdir(parents=True, exist_ok=True)
            (evidence / f"now/{slug}.txt").write_text(done.stdout[-3000:])
        proof = sorted((evidence / "now").glob(f"*{slug}.txt"))
        return done.returncode == 0, f"[proof](now/{proof[-1].name})" if proof else "no evidence"

    found = features()
    results: dict[str, tuple[str, str]] = {}
    launch = subprocess.run(
        [sys.executable, LL, "--run", run, "launch", "--skill", "verify-now"], cwd=ROOT
    )
    if launch.returncode:
        print("FAIL  the throwaway database could not be made")
        return 1
    try:
        step("seed", ["ll", "seed-corpus"])
        for name, command in CHECKS.items():
            if name not in found:
                results[name] = ("FAIL", "it has a check but no longer exists")
            elif name in SEC and not sec:
                results[name] = ("NOT CHECKED", "needs the SEC: run with --sec")
            else:
                ok, proof = step(name, command)
                results[name] = ("PASS" if ok else "FAIL", proof)
    finally:
        cleanup = subprocess.run([sys.executable, LL, "--run", run, "cleanup"], cwd=ROOT)
    for name in found:
        results.setdefault(name, ("NOT CHECKED", "no check written"))
    results["clean-up, real data unchanged"] = ("FAIL" if cleanup.returncode else "PASS", "")

    git = ["git", "log", "-1", "--format=%h %s"]
    commit = subprocess.run(git, cwd=ROOT, capture_output=True, text=True).stdout.strip()
    rows = [f"| {name} | {result} | {note} |" for name, (result, note) in results.items()]
    summary = evidence / "summary.md"
    summary.write_text(
        f"# What works, {datetime.now(UTC):%Y-%m-%d %H:%M} UTC\n\nCommit: {commit}\n\n"
        "| Feature | Result | Proof or reason |\n| --- | --- | --- |\n" + "\n".join(rows) + "\n"
    )
    for name, (result, note) in results.items():
        print(f"{result:12} {name}" + (f"  ({note})" if result == "NOT CHECKED" else ""))
    print(f"summary: {summary.relative_to(ROOT)}")
    return int(any(result == "FAIL" for result, _ in results.values()))


if __name__ == "__main__":
    sys.exit(main())

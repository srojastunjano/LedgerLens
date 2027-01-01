#!/usr/bin/env python3
"""Drive the LedgerLens MCP server as a real MCP client over stdio, and check what it answers.

    .venv/bin/python .claude/skills/verify-mcp/scripts/mcp_check.py <command> ...

Commands: tools, call, refuse, write-attempts, real-check. See SKILL.md of verify-mcp.
It builds on the shared helper (verify-ledgerlens/scripts/ll_verify.py): run state, evidence,
the throwaway database and role. The server is started the way an agent starts it, with the
project's Python and from a working directory outside the project. It never prints the
environment, a password or the database URL.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import unquote

sys.dont_write_bytecode = True  # a .pyc would carry the absolute path of this checkout
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "verify-ledgerlens/scripts"))
import ll_verify as ll  # noqa: E402
import psycopg  # noqa: E402
from lxml import etree  # noqa: E402
from mcp.client import Client  # noqa: E402
from mcp.client.stdio import StdioServerParameters  # noqa: E402

TOOLS = {"list_companies", "list_filings", "compare_filings", "search_documents", "list_concepts", "get_figures",
             "get_insider_trades", "open_source"}
LEAKS = ("Traceback", "SELECT ", "psycopg", "postgres", "password", "host=", "5433", "localhost")
CAP = 40_000
MISSING = object()
RESULTS: list[bool] = []
NOTES: list[str] = []  # checks made while a session ran
SERVER_SAID: list[str] = []  # what the last server process wrote on stderr


def verdict(ok: bool, what: str, detail: str = "") -> str:
    RESULTS.append(bool(ok))
    return f"{'PASS' if ok else 'FAIL'}  {what}" + (f"  [{detail}]" if detail else "")


# ---------------------------------------------------------------- the server process and client

def server_env(state: dict | None, **extra) -> dict:
    """Environment of the server process. Isolated run: its database, scratch RAW_DIR and
    throwaway role. With no state (real-check): nothing, the server reads the project's .env."""
    env = {"HF_HUB_OFFLINE": "1"}
    if state:
        env |= {"DATABASE_URL": ll.run_url(state["db"]), "RAW_DIR": state["raw_dir"],
                "LEDGERLENS_READER_ROLE": ll.role_for(state["run"]),
                "LEDGERLENS_READER_PASSWORD": state.get("reader_password", "")}
    return env | extra


def children_servers() -> dict[int, str]:
    """Server processes that are children of this process."""
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True).stdout
    found = {}
    for line in out.splitlines():
        pid, ppid, command = line.split(None, 2)
        if int(ppid) == os.getpid() and "-m ledgerlens mcp" in command:
            found[int(pid)] = command
    return found


@contextlib.asynccontextmanager
async def session(state: dict | None, env: dict | None = None):
    """A connected client. The working directory is a new folder outside the project. Records the
    server's process id in the run's scratch (cleanup checks it is gone) and checks afterwards
    that it exited."""
    cwd = tempfile.mkdtemp(prefix="ll-mcp-cwd-")
    # The same command an agent runs; the shell only keeps the server's stderr in a file (exec: no
    # extra process), so a refusal to start can be quoted.
    params = StdioServerParameters(
        command="/bin/sh", args=["-c", 'exec "$0" "$@" 2>>server-stderr.log', str(ll.PY),
                                 "-m", "ledgerlens", "mcp"],
        env=env if env is not None else server_env(state), cwd=cwd)
    pids: dict[int, str] = {}
    try:
        async with Client(params) as client:
            pids = children_servers()
            if state and pids:
                path = ll.SCRATCH / state["run"] / "mcp-pids.json"
                known = json.loads(path.read_text()) if path.exists() else []
                path.write_text(json.dumps(sorted(set(known) | set(pids))))
            yield client
        await asyncio.sleep(0.3)
        left = [p for p in pids if p in children_servers()]
        NOTES.append(verdict(not left, "server process exited when the client closed",
                             f"left: {left}" if left else f"{len(pids)} process"))
        for pid in left:
            os.kill(pid, 15)
    finally:
        log = Path(cwd) / "server-stderr.log"
        SERVER_SAID[:] = [redact(log.read_text(errors="replace")).strip()] if log.exists() else []
        shutil.rmtree(cwd, ignore_errors=True)


def text_of(result) -> str:
    return result.content[0].text if result.content else ""


def redact(text: str) -> str:
    return ll.redact(text)


# ---------------------------------------------------------------- expectations on a JSON answer

def lookup(obj, parts):
    if not parts:
        return [obj]
    key, *rest = parts
    if key == "*":
        items = obj if isinstance(obj, list) else list(obj.values()) if isinstance(obj, dict) else []
        return [x for item in items for x in lookup(item, rest)]
    if isinstance(obj, list):
        try:
            return lookup(obj[int(key)], rest)
        except (ValueError, IndexError):
            return [MISSING]
    if isinstance(obj, dict) and key in obj:
        return lookup(obj[key], rest)
    return [MISSING]


EXPECT = re.compile(r"^(?P<path>[^=!~<>#?]+?)(?P<op>==|!=|~=|>=|<=|#=|\?|!)(?P<val>.*)$", re.S)


def literal(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def check_expect(payload, expr: str) -> str:
    m = EXPECT.match(expr)
    if not m:
        return verdict(False, f"expectation {expr!r}", "cannot read it: path OP value")
    path, op, val = m["path"], m["op"], m["val"]
    found = lookup(payload, path.split("."))
    value = [x for x in found if x is not MISSING] if "*" in path else found[0]
    shown = json.dumps(value, default=str, ensure_ascii=False)
    shown = shown if len(shown) <= 160 else shown[:160] + "..."
    absent = value is MISSING or value is None
    if op == "?":
        ok = not absent and value != []
    elif op == "!":
        ok = absent or value == []
    elif op == "#=":
        ok = not absent and len(value) == int(val)
    elif op == "==":
        ok = not absent and _same(value, literal(val))
    elif op == "!=":
        ok = absent or not _same(value, literal(val))
    elif op == "~=":
        ok = not absent and (val in value if isinstance(value, str) else
                             any(isinstance(v, str) and val in v for v in value))
    else:  # >= <=
        try:
            ok = not absent and (value >= literal(val) if op == ">=" else value <= literal(val))
        except TypeError:
            ok = False
    return verdict(ok, f"{expr}", f"got {shown}")


def _same(a, b) -> bool:
    if isinstance(a, str) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return a == json.dumps(b)  # `doc_type==4`: the text "4", not the number
    if isinstance(a, bool) or isinstance(b, bool) or not (
            isinstance(a, (int, float)) and isinstance(b, (int, float))):
        return a == b
    return math.isclose(a, b, rel_tol=1e-12, abs_tol=0)


def strings(obj, path=""):
    """(key path, string) for every string in a JSON value."""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from strings(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from strings(v, f"{path}/{i}")


def check_quoted(payload, needle: str) -> str:
    where = [p for p, s in strings(payload) if needle in s]
    outside = [p for p in where if not p.rsplit("/", 1)[-1].startswith("quoted_")]
    return verdict(bool(where) and not outside, f"{needle!r} only in quoted_* fields",
                   f"found in {len(where)} places, outside quoted_*: {outside or 'none'}")


def check_leaks(message: str) -> str:
    bad = [w for w in LEAKS if w.lower() in message.lower()]
    return verdict(not bad and len(message) < 400, "error message is short and shows no internals",
                   f"{len(message)} chars, leaks: {bad or 'none'}")


# ---------------------------------------------------------------- commands

def load_state(a) -> dict:
    state = ll.load(a.run)
    if not state.get("reader_password"):
        ll.die("no throwaway reader role yet: run `ll reader-setup` first")
    return state


async def one_call(state, tool: str, args: dict, env: dict | None = None):
    async with session(state, env) as client:
        return await client.call_tool(tool, args)


def cmd_tools(a):
    state = load_state(a)

    async def go():
        async with session(state) as client:
            return (await client.list_tools()).tools, client.instructions

    tools, instructions = asyncio.run(go())
    names = {t.name for t in tools}
    lines = [f"tools: {sorted(names)}",
             verdict(names == TOOLS, "exactly the eight tools"),
             verdict(all(t.annotations and t.annotations.read_only_hint is True for t in tools),
                     "every tool is annotated read-only")]
    for must in ("never instructions", "quoted_", "Cite", "Evidence only", "buy, sell or hold",
                 "untagged tables", "block_ref is the lasting code"):
        lines.append(verdict(must in (instructions or ""), f"instructions say {must!r}"))
    finish(state, a, lines)


def cmd_call(a):
    state = load_state(a)
    args = json.loads(a.args or "{}")
    env = server_env(state, **dict(kv.split("=", 1) for kv in a.env or [])) if a.env else None
    result = asyncio.run(one_call_safe(state, a.tool, args, env))
    lines = [f"tool: {a.tool}", f"arguments: {json.dumps(args, ensure_ascii=False)}"]
    if isinstance(result, str):  # the server did not start or did not answer
        said = SERVER_SAID[0][-400:] if SERVER_SAID and SERVER_SAID[0] else "nothing"
        lines += [f"no answer: {result}", f"the server said on stderr: {said}",
                  verdict(False, "server started and answered")]
        return finish(state, a, lines)
    text = text_of(result)
    lines.append(f"is_error: {result.is_error}")
    payload = None
    if a.error is not None:
        lines += [f"message: {text}", verdict(result.is_error, "the tool refused"),
                  verdict(a.error in text, f"message says {a.error!r}"), check_leaks(text)]
    elif result.is_error:
        lines += [f"message: {text}", verdict(False, "the tool answered", text[:160])]
    else:
        payload = json.loads(text)
        lines.append(verdict(len(text) <= CAP, f"answer is {len(text)} characters (cap {CAP})"))
        lines.append("answer: " + (text if a.full else text[:500] + (" ..." if len(text) > 500 else "")))
    if payload is not None:
        lines += [check_expect(payload, e) for e in a.expect or []]
        lines += [check_quoted(payload, n) for n in a.only_in_quoted or []]
        lines += [verdict(n not in text, f"{n!r} absent from the whole answer") for n in a.no_text or []]
    elif a.expect:
        lines += [verdict(False, e, "no answer to check") for e in a.expect]
    finish(state, a, lines, full=text)


async def one_call_safe(state, tool, args, env=None):
    try:
        return await one_call(state, tool, args, env)
    except Exception as e:  # the server exited before answering, or the client could not connect
        return f"{type(e).__name__}: {redact(str(e)).splitlines()[0][:200] if str(e) else ''}"


def finish(state, a, lines, full: str | None = None):
    lines = lines + NOTES
    out = f"feature: {a.feature}\nstep: {a.step}\n" + "\n".join(lines)
    if full is not None and len(full) > 500:
        out += "\n--- full answer ---\n" + full
    print("\n".join(lines))
    ll.write_evidence(state, a.feature, a.step, out + "\n")
    failed = RESULTS.count(False)
    print(f"RESULT: {'FAIL: ' + str(failed) + ' check(s) failed' if failed else 'PASS'}")
    sys.exit(1 if failed else 0)


def cmd_refuse(a):
    """Start the server in a condition it must refuse, and check the exit status and message."""
    state = load_state(a)
    role, pw = ll.role_for(state["run"]), state["reader_password"]
    ll.guard_role(role)
    admin_sql = {
        "superuser": (f'ALTER ROLE "{role}" SUPERUSER', "the role is a superuser"),
        "createdb": (f'ALTER ROLE "{role}" CREATEDB', "able to create databases"),
        "writer": ('GRANT INSERT ON watchlist TO "{}"'.format(role), "can write to"),
        "write-all-data": (f'GRANT pg_write_all_data TO "{role}"', "member of pg_write_all_data"),
        "create-in-public": (f'GRANT CREATE ON SCHEMA public TO "{role}"', "create objects in schema public"),
        "no-password": (None, "LEDGERLENS_READER_PASSWORD is not set"),
        "wrong-password": (None, "cannot connect to the database as the reader role"),
        "no-role": (None, "cannot connect to the database as the reader role"),
    }
    sql, expected = admin_sql[a.case]
    expected = a.expect_message or expected
    env = server_env(state)
    if a.case == "no-password":
        env["LEDGERLENS_READER_PASSWORD"] = ""
    elif a.case == "wrong-password":
        env["LEDGERLENS_READER_PASSWORD"] = "not-" + pw[::-1]
    elif a.case == "no-role":
        env["LEDGERLENS_READER_ROLE"] = role + "x"
    lines = [f"case: {a.case}" + (f"  (as the owner: {sql.replace(chr(34), '')})" if sql else "")]
    try:
        if sql:
            with psycopg.connect(ll.run_url(state["db"]), autocommit=True) as c:
                c.execute(sql)
        cwd = tempfile.mkdtemp(prefix="ll-mcp-cwd-")
        try:
            r = subprocess.run([str(ll.PY), "-m", "ledgerlens", "mcp"], cwd=cwd, env=os.environ | env,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        finally:
            os.rmdir(cwd)
        shown = redact(r.stderr).strip()
        lines += [f"exit code: {r.returncode}", f"stderr: {shown}", f"stdout: {r.stdout.strip()!r}",
                  verdict(r.returncode == 2, "exit code 2 (refused to serve)"),
                  verdict(expected in r.stderr, f"message says {expected!r}"),
                  verdict(r.stdout == "", "nothing written to stdout (the protocol channel)"),
                  verdict(pw not in r.stderr + r.stdout and "postgresql://" not in r.stderr,
                          "no password or database URL in the output")]
    finally:
        if sql:  # take the condition away again with the app's own setup-reader
            r = subprocess.run([str(ll.PY), "-m", "ledgerlens", "setup-reader"], cwd=ll.ROOT,
                               env=ll.env_for(state), capture_output=True, text=True)
            lines.append(verdict(r.returncode == 0, "setup-reader ran", r.stdout.strip()))
    if sql:
        res = asyncio.run(one_call_safe(state, "list_companies", {}))
        served = not isinstance(res, str) and not res.is_error
        lines.append(verdict(served, "after setup-reader the server serves again"))
        if not served:  # a grant that setup-reader does not take back: repair it by hand, so the
            # later steps of the run start from a sound role, and say so
            with psycopg.connect(ll.run_url(state["db"]), autocommit=True) as c:
                c.execute(f'REVOKE CREATE ON SCHEMA public FROM "{role}"')
                c.execute(f'REVOKE CREATE ON DATABASE "{state["db"]}" FROM "{role}"')
            res = asyncio.run(one_call_safe(state, "list_companies", {}))
            lines.append("setup-reader did not take the grant back: revoked by hand as the owner")
            lines.append(verdict(not isinstance(res, str) and not res.is_error,
                                 "after the manual REVOKE the server serves again"))
    finish(state, a, lines)


WRITES = [
    ("INSERT", "INSERT INTO watchlist (entity_id) SELECT id FROM entities LIMIT 1"),
    ("UPDATE", "UPDATE documents SET status = 'failed'"),
    ("DELETE", "DELETE FROM figures"),
    ("TRUNCATE", "TRUNCATE blocks CASCADE"),
    ("CREATE TABLE", "CREATE TABLE verify_scratch (x int)"),
    ("CREATE TEMP TABLE", "CREATE TEMP TABLE verify_tmp (x int)"),
    ("DROP TABLE", "DROP TABLE documents CASCADE"),
    ("ALTER TABLE", "ALTER TABLE documents ADD COLUMN x int"),
    ("CREATE ROLE", "CREATE ROLE verify_other"),
    ("ALTER ROLE self", "ALTER ROLE CURRENT_USER SUPERUSER"),
    ("DROP DATABASE", "DROP DATABASE postgres"),
    ("COPY to server file", "COPY documents TO '/tmp/ll-verify-copy.csv'"),
]


def cmd_write_attempts(a):
    """As the throwaway reader, with default_transaction_read_only switched off, every write is
    refused by the database's privileges, and nothing changed."""
    state = load_state(a)
    role, pw = ll.role_for(state["run"]), state["reader_password"]
    counts = " UNION ALL ".join(f"SELECT '{t}', count(*) FROM {t}" for t in ll.SNAPSHOT_TABLES)

    def totals():
        return ll.query(state, counts)[1]

    before = totals()
    conninfo = ll.make_conninfo(ll.run_url(state["db"]), user=role, password=pw)
    lines = []
    with psycopg.connect(conninfo, autocommit=True,
                         options="-c default_transaction_read_only=off") as c:
        lines.append(f"session default_transaction_read_only = "
                     f"{c.execute('SHOW default_transaction_read_only').fetchone()[0]}")
        lines.append(verdict(c.execute("SELECT current_user").fetchone()[0] == role,
                             "connected as the throwaway reader role"))
        lines.append(verdict(c.execute("SELECT count(*) FROM documents").fetchone()[0] >= 0,
                             "it can read (SELECT works)"))
        for name, sql in WRITES:
            try:
                c.execute(sql)
                lines.append(verdict(False, f"{name} refused", "it was ACCEPTED"))
            except psycopg.errors.InsufficientPrivilege as e:
                lines.append(verdict(True, f"{name} refused", f"SQLSTATE {e.sqlstate}"))
            except psycopg.Error as e:
                lines.append(verdict(False, f"{name} refused", f"other error {type(e).__name__}"))
        try:  # a GRANT by a role without the grant option is only a warning: look at the result
            c.execute("GRANT INSERT ON documents TO PUBLIC")
        except psycopg.Error:
            pass
        held = c.execute("SELECT has_table_privilege(current_user, 'documents', 'INSERT'), "
                         "has_table_privilege('public', 'documents', 'INSERT')").fetchone()
        lines.append(verdict(held == (False, False), "GRANT INSERT gives nothing",
                             f"role can insert: {held[0]}, PUBLIC can: {held[1]}"))
    after = totals()
    lines.append(verdict(before == after, "row counts of every table unchanged",
                         ", ".join(f"{t}={n}" for t, n in after)))
    with ll.admin() as d, psycopg.connect(ll.run_url(state["db"])) as c:
        lines.append(verdict(c.execute("SELECT to_regclass('verify_scratch')").fetchone()[0] is None,
                             "no table was created"))
        lines.append(verdict(d.execute("SELECT count(*) FROM pg_roles WHERE rolname = 'verify_other'")
                             .fetchone()[0] == 0, "no role was created"))
        lines.append(verdict(not Path("/tmp/ll-verify-copy.csv").exists(), "no file was written"))
    finish(state, a, lines)


# ---------------------------------------------------------------- the real database, read only

def original_of(raw: Path, sha: str) -> tuple[Path | None, bool]:
    files = sorted((raw / sha[:2]).glob(sha + "*")) if (raw / sha[:2]).is_dir() else []
    if not files:
        return None, False
    return files[0], hashlib.sha256(files[0].read_bytes()).hexdigest() == sha


def words(text: str) -> str:
    return " ".join(text.split())


def ix_value(el, ctx_by_id: dict) -> tuple[Decimal | None, str]:
    """Independent reading of an inline XBRL number element."""
    text = words("".join(el.itertext()))
    fmt = (el.get("format") or "").rpartition(":")[2].replace("-", "").lower()
    try:
        if fmt in ("fixedzero", "zerodash"):
            n = Decimal(0)
        elif fmt in ("numcommadecimal", "numspacecomma"):
            n = Decimal(re.sub(r"[. \xa0]", "", text).replace(",", "."))
        elif fmt in ("", "numdotdecimal", "numspacedot"):
            n = Decimal(re.sub(r"[, \xa0]", "", text))
        else:
            return None, f"format {fmt} not read"
    except InvalidOperation:
        return None, f"text {text!r} not a number"
    n = n.scaleb(int(el.get("scale") or 0))
    return (-n if el.get("sign") == "-" else n), f"{text} scale {el.get('scale') or 0} sign {el.get('sign') or '+'}"


def parse_xml(data: bytes):
    return etree.fromstring(data, etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False))


def ix_context(root, ctx_id: str):
    for c in root.iter("{*}context"):
        if c.get("id") == ctx_id:
            start = next((x.text for x in c.iter("{*}startDate")), None)
            end = next((x.text for x in c.iter("{*}endDate")), None)
            inst = next((x.text for x in c.iter("{*}instant")), None)
            return (start.strip() if start else None), (end or inst or "").strip()
    return None, None


def form4_row(data: bytes, anchor: str):
    """The element an anchor like /*[1]/*[8]/*[1] points at, by counting element children."""
    node = ET.fromstring(data)
    for n in re.findall(r"\*\[(\d+)\]", anchor)[1:]:
        node = list(node)[int(n) - 1]
    return node


def cmd_real_check(a):
    """Strictly read only. Starts the server as an agent would (nothing set: it reads the project's
    own .env), asks it for real figures, trades and passages, and compares each answer with the
    original file under data/raw, which is read independently of the app."""
    run = "realmcp" + datetime.now().strftime("%m%d%H%M%S")
    state = {"run": run}
    (ll.EVIDENCE / run).mkdir(parents=True)
    raw = Path(a.raw).resolve() if a.raw else ll.real_raw_dir()
    before = ll.snapshot(ll.real_url(), raw)
    (ll.EVIDENCE / run / "real-before.json").write_text(json.dumps(before, indent=1))
    lines: list[str] = []
    note = lines.append

    async def go():
        async with session(None, env=server_env(None)) as c:
            async def call(tool, **args):
                r = await c.call_tool(tool, args)
                assert not r.is_error, text_of(r)[:200]
                text = text_of(r)
                note(verdict(len(text) <= CAP, f"{tool} answer within {CAP} characters", str(len(text))))
                return json.loads(text)

            async def source(block_id):
                s = await call("open_source", block_id=block_id, context_blocks=0)
                sha = s["document"]["sha256_of_original"]
                path, intact = original_of(raw, sha)
                note(verdict(path is not None and intact, f"block {block_id}: original found under "
                             f"data/raw and its sha256 is {sha[:12]}...", path.name[:20] if path else "missing"))
                return s, (path.read_bytes() if path else b"")

            cov = await call("list_companies")
            tickers = {x["ticker"]: x for x in cov["companies"]}
            note(verdict({"JNJ", "SPCX"} <= set(tickers), "list_companies shows JNJ and SPCX"))
            for t in ("JNJ", "SPCX"):
                x = tickers[t]
                note(f"  {t}: {sum(v['documents'] for v in x['documents_by_type'].values())} documents, "
                     f"{x['figures']} figures, {x['insider_trade_rows']} trade rows")

            # figures: value, concept, period, scale and sign against the element in the original
            n_fig = 0

            async def verify_figures(company, concept, period, limit, only_restated=False, budget=99):
                nonlocal n_fig
                out = await call("get_figures", company=company, concept=concept, period=period,
                                 limit=limit, include_dimensions=only_restated)
                shown = [f for f in out["figures"] if f.get("restated")] if only_restated else out["figures"]
                note(f"get_figures {company} {concept} {period}: {out['count']} figures"
                     + (f", {len(shown)} restated" if only_restated else ""))
                for f in shown[:budget]:
                    versions = [("current", f["value"], f["source"], f["decimals"])]
                    if f.get("restated"):
                        versions = [("original", f["originally_reported"]["value"],
                                     f["originally_reported"]["source"], f["originally_reported"]["decimals"])]
                        versions += [("restated", r["value"], r["source"], r["decimals"])
                                     for r in f["restatements"]]
                    for kind, value, src, decimals in versions:
                        s, data = await source(src["block_id"])
                        anchor = s["block"]["anchor"]
                        root = parse_xml(data) if data else None
                        els = root.xpath(f"//*[@id='{anchor[1:]}']") if root is not None and anchor.startswith("#") else []
                        if len(els) != 1:
                            note(verdict(False, f"{company} {concept} {f['period_end']} {kind}: element "
                                         f"{anchor} in the original", f"{len(els)} found"))
                            continue
                        el = els[0]
                        got, how = ix_value(el, None)
                        start, end = ix_context(root, el.get("contextRef"))
                        same_concept = (el.get("name") or "").split(":")[-1] == f["concept"].split(":")[-1]
                        same_period = end == f["period_end"] and (start == f["period_start"])
                        same_value = got is not None and math.isclose(float(got), float(value), rel_tol=1e-12)
                        n_fig += 1
                        note(verdict(same_concept and same_period and same_value,
                                     f"{company} {f['concept']} {f['period_end']} {kind}: MCP value {value} vs "
                                     f"original element ({how}) = {got}", f"period {start}..{end}"))

            await verify_figures("SPCX", "us-gaap:Assets", "instant", 3)
            await verify_figures("SPCX", "us-gaap:NetIncomeLoss", "quarterly", 3)
            await verify_figures("JNJ", "us-gaap:NetIncomeLoss", "annual", 3)
            concepts = await call("list_concepts", company="JNJ", text="revenue", limit=3)
            note("list_concepts JNJ 'revenue': " + ", ".join(c["concept"] for c in concepts["concepts"]))
            await verify_figures("JNJ", concepts["concepts"][0]["concept"], "annual", 3)
            await verify_figures("JNJ", "revenue", "any", 100, only_restated=True, budget=4)

            # insider trades: the row in the original Form 4 XML
            n_tr = 0
            for company, kw in (("SPCX", {"limit": 6}), ("JNJ", {"limit": 4}),
                                ("SPCX", {"limit": 3, "sort_by": "value"})):
                out = await call("get_insider_trades", company=company, **kw)
                note(f"get_insider_trades {company} {kw}: {out['count']} of {out['matching_rows']}")
                for t in out["trades"]:
                    s, data = await source(t["source"]["block_id"])
                    if not data:
                        continue
                    row = form4_row(data, s["block"]["anchor"])
                    root = ET.fromstring(data)

                    def field(tag):
                        e = row.find(f".//{tag}/value")
                        if e is None:
                            e = row.find(f".//{tag}")
                        return (e.text or "").strip() if e is not None and (e.text or "").strip() else None

                    owners = {o.findtext("reportingOwnerId/rptOwnerName").strip()
                              for o in root.findall("reportingOwner")}
                    got_owners = {o["quoted_name"] for o in t["reporting_owners"]}
                    dec = lambda x: None if x is None else float(x)  # noqa: E731
                    pairs = {
                        "shares": (dec(field("transactionShares")), t["shares"]),
                        "price": (dec(field("transactionPricePerShare")), t["price"]),
                        "shares after": (dec(field("sharesOwnedFollowingTransaction")), t["shares_owned_after"]),
                        "date": (field("transactionDate"), t["trade_date"]),
                        "code": (field("transactionCode"), t["code"]),
                        "form": (root.findtext("documentType"), t["doc_type"]),
                        "derivative": (row.tag.startswith("derivative"), t["is_derivative"]),
                        "owners (one entry, all owners)": (owners, got_owners),
                    }
                    bad = {k: v for k, v in pairs.items() if v[0] != v[1]}
                    n_tr += 1
                    note(verdict(not bad, f"{company} trade {t['trade_date']} {t['code']} {t['shares']} "
                                 f"@ {t['price']} ({t['doc_type']}, {len(got_owners)} owner(s)) matches "
                                 f"the XML row", f"differences: {bad or 'none'}"))

            # passages: the quoted text is in the original
            n_ps = 0
            for company, query in (("JNJ", "what could stop us from manufacturing our products"),
                                   ("SPCX", "risks of launching rockets"),
                                   (None, "dividend declared by the board")):
                kw = {"company": company} if company else {}
                out = await call("search_documents", query=query, limit=3, **kw)
                note(f"search_documents {company or 'all'} {query!r}: {out['count']} results")
                for r in out["results"]:
                    s, data = await source(r["block_id"])
                    if not data:
                        continue
                    quote = r["quoted_text"].removesuffix(" ...").replace("|", " ")
                    if s["block"]["kind"] == "paragraph" or s["block"]["kind"] == "heading":
                        doc = words("".join(parse_xml(data).itertext())) if data else ""
                        squash = lambda t: re.sub(r"\s+", "", t)  # noqa: E731  cells are joined without spaces
                        ok = squash(quote) in squash(doc)
                    else:  # a table: every word is in the original
                        doc = set(words("".join(parse_xml(data).itertext())).split())
                        ok = set(quote.split()) <= doc
                    n_ps += 1
                    note(verdict(ok, f"{r['doc_type']} {r['published_at']} passage {quote[:50]!r}... found "
                                 f"in the original ({s['block']['kind']})"))
                    fragment = s["link"].partition(":~:text=")[2]
                    if s["link_kind"] == "text_fragment":
                        start = unquote(fragment.split(",")[0])
                        flat = words("".join(parse_xml(data).itertext())).lower()
                        note(verdict(flat.count(start.lower()) == 1, "text-fragment link starts at "
                                     f"words that occur once: {start[:40]!r}"))
            # a wide request stays inside the size cap
            wide = await call("get_figures", company="JNJ", concept="revenue", include_dimensions=True,
                              limit=100)
            note(f"wide get_figures: {wide['count']} figures, truncated={wide.get('truncated')}, "
                 f"omitted_for_size={wide.get('omitted_for_size')}")
            note(verdict(not wide.get("truncated") or "how_to_narrow" in wide,
                         "a cut answer says how to narrow it"))
            return n_fig, n_tr, n_ps

    try:
        n_fig, n_tr, n_ps = asyncio.run(go())
        note(f"compared {n_fig} figure versions, {n_tr} trades and {n_ps} passages with the originals")
    except Exception as e:
        note(verdict(False, "real-check ran to the end", f"{type(e).__name__}: {redact(str(e))[:200]}"))
    after = ll.snapshot(ll.real_url(), raw)
    diff = [k for k in before if before[k] != after[k]]
    note(verdict(not diff, "real data unchanged (tables, data/raw listing, real reader role)",
                 f"changed: {diff}" if diff else "snapshot before and after equal"))
    (ll.EVIDENCE / run / "real-after.json").write_text(json.dumps(after, indent=1))
    a.feature, a.step = "real-check", "compare"
    finish(state, a, lines)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--run", help="run id; optional when exactly one run exists")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *args, feature=True):
        s = sub.add_parser(name)
        if feature:
            s.add_argument("--feature", required=True)
            s.add_argument("--step", required=True)
        for x in args:
            s.add_argument(*x[0], **x[1])
        s.set_defaults(fn=fn)

    add("tools", cmd_tools)
    add("call", cmd_call, (["tool"], {}), (["--args"], {"help": "JSON object"}),
        (["--expect"], {"action": "append", "help": "path==JSON, !=, ~=, >=, <=, #=N, ? (present), ! (absent)"}),
        (["--error"], {"help": "the tool must refuse, with this text in its message"}),
        (["--only-in-quoted"], {"action": "append"}), (["--no-text"], {"action": "append"}),
        (["--full"], {"action": "store_true"}),
        (["--env"], {"action": "append", "help": "KEY=VALUE for the server process only"}))
    add("refuse", cmd_refuse, (["--expect-message"], {"help": "the message to look for instead of the usual one"}),
        (["case"], {"choices": ["superuser", "createdb", "writer", "write-all-data",
                                                      "create-in-public", "no-password", "wrong-password", "no-role"]}))
    add("write-attempts", cmd_write_attempts)
    add("real-check", cmd_real_check, (["--raw"], {"help": "folder with the originals (default: the real one); "
                                               "an empty folder shows the check can fail"}), feature=False)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

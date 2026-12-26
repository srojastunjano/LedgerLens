#!/usr/bin/env python3
"""Isolated verification runs of LedgerLens. Run with the project venv, from anywhere:

    .venv/bin/python .claude/skills/verify-ledgerlens/scripts/ll_verify.py <command> ...

Commands: launch, doctor, run, sql, check-raw, tamper, trace, corrupt, seed-sample, seed-corpus,
reader-setup, guard, cleanup, scan.
See SKILL.md. A run owns one database (ledgerlens_verify_<id>) and one scratch RAW_DIR.
It never touches the real database or data/raw, and never prints the environment.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parents[4]
PY = ROOT / ".venv/bin/python"
SCRATCH = ROOT / "data/verify-scratch"  # removed by cleanup
EVIDENCE = ROOT / "data/verify-evidence"  # kept by cleanup
CONTAINER = "ledgerlens-db"
PREFIX = "ledgerlens_verify_"
NAME_RE = re.compile(r"^ledgerlens_verify_[a-z0-9]{1,30}$")
RUN_RE = re.compile(r"^[a-z0-9]{1,30}$")
ROLE_PREFIX = "ledgerlens_verifyrd_"  # the run's throwaway reader role (verify-mcp)
ROLE_RE = re.compile(r"^ledgerlens_verifyrd_[a-z0-9]{1,30}$")
FIXTURES = ROOT / ".claude/skills/verify-ledgerlens/fixtures"
MIGRATIONS = ROOT / "src/ledgerlens/migrations"

sys.path.insert(0, str(ROOT / "src"))
from ledgerlens.config import settings  # noqa: E402  (reads .env; real env variables win)
from ledgerlens.reader import resolve_anchor  # noqa: E402

SNAPSHOT_TABLES = ["watchlist", "entities", "entity_identifiers", "documents", "blocks",
                   "figures", "insider_trades", "quarantine"]


def die(msg: str, code: int = 2):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------- guard and database admin

def guard(name: str) -> None:
    """Only databases this skill created may be dropped. Raises on anything else."""
    if not NAME_RE.fullmatch(name or ""):
        raise ValueError(f"refusing to touch database {name!r}: not {PREFIX}<id>")
    real = conninfo_to_dict(settings.database_url).get("dbname")
    if name == real:
        raise ValueError(f"refusing to touch database {name!r}: it is the real database")


def role_for(run: str) -> str:
    return ROLE_PREFIX + run


def guard_role(name: str) -> None:
    """Only roles this skill created may be dropped or altered. Raises on anything else."""
    if not ROLE_RE.fullmatch(name or ""):
        raise ValueError(f"refusing to touch role {name!r}: not {ROLE_PREFIX}<id>")
    if name == settings.reader_role:
        raise ValueError(f"refusing to touch role {name!r}: it is the real reader role")


def real_url() -> str:
    return settings.database_url


def run_url(db: str) -> str:
    return make_conninfo(real_url(), dbname=db)


def admin():
    return psycopg.connect(make_conninfo(real_url(), dbname="postgres"), autocommit=True)


def create_database(conn, name: str) -> None:
    guard(name)
    conn.execute(f'CREATE DATABASE "{name}"')


def drop_database(conn, name: str) -> None:
    """The only place that drops. `conn` is an admin connection."""
    guard(name)
    conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# ---------------------------------------------------------------- run state and evidence

def load(run: str | None) -> dict:
    runs = sorted(p.parent.name for p in SCRATCH.glob("*/run.json"))
    if run is None:
        if len(runs) != 1:
            die(f"pass --run: found runs {runs or 'none'}")
        run = runs[0]
    path = SCRATCH / run / "run.json"
    if not path.exists():
        die(f"no run {run!r} (found {runs or 'none'})")
    state = json.loads(path.read_text())
    return state | {"raw_dir": str(ROOT / state["raw_dir"])}  # stored relative: no home path


def stored(state: dict) -> dict:
    return state | {"raw_dir": str(Path(state["raw_dir"]).relative_to(ROOT))}


def env_for(state: dict) -> dict:
    """The environment of every app process of a run. The reader role and its password are always
    the run's own (empty until `reader-setup`): `.env` holds the real ones, and `setup-reader`
    would otherwise alter the real role."""
    return os.environ | {"DATABASE_URL": run_url(state["db"]), "RAW_DIR": state["raw_dir"],
                         "LEDGERLENS_READER_ROLE": role_for(state["run"]),
                         "LEDGERLENS_READER_PASSWORD": state.get("reader_password", "")}


def evidence_dir(state: dict, feature: str) -> Path:
    d = EVIDENCE / state["run"] / feature
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_evidence(state: dict, feature: str, step: str, text: str, **info) -> Path:
    d = evidence_dir(state, feature)
    path = d / f"{len(list(d.glob('*.txt'))) + 1:02d}-{step}.txt"
    path.write_text(text)
    entry = {"feature": feature, "step": step, "file": str(path.relative_to(ROOT)), **info}
    with (EVIDENCE / state["run"] / "log.jsonl").open("a") as f:
        f.write(json.dumps(entry) + "\n")
    print(f"[evidence] {entry['file']}")
    return path


def query(state: dict, sql: str, params=()):
    """Read-only query on the run database. Returns (column names, rows)."""
    with psycopg.connect(run_url(state["db"])) as conn:
        conn.read_only = True
        cur = conn.execute(sql, params or None)
        return [c.name for c in cur.description], cur.fetchall()


def table(cols, rows) -> str:
    lines = [" | ".join(cols)] + [" | ".join("" if v is None else str(v) for v in r) for r in rows]
    return "\n".join(lines) + f"\n({len(rows)} rows)"


# ---------------------------------------------------------------- real-data snapshot

def snapshot(url: str, raw_dir: Path) -> dict:
    """Counts and content hashes of the real data, read-only. Excludes what index/search add
    (documents.indexed_at, passages)."""
    snap = {}
    order = {"watchlist": "t.entity_id", "entity_identifiers": "t.scheme, t.value"}
    with psycopg.connect(url) as conn:
        conn.read_only = True
        for t in SNAPSHOT_TABLES:
            row = "to_jsonb(t) - 'indexed_at'"
            if t == "blocks":
                row = "(to_jsonb(t) - 'text') || jsonb_build_object('text_md5', md5(t.text))"
            count, digest = conn.execute(
                f"SELECT count(*), md5(coalesce(string_agg(({row})::text, E'\\n' "
                f"ORDER BY {order.get(t, 't.id')}), '')) FROM {t} t"
            ).fetchone()
            snap[t] = f"{count} rows, md5 {digest}"
    with psycopg.connect(url) as conn:  # the real reader role: attributes, settings, grants; no password
        conn.read_only = True
        role = conn.execute(
            "SELECT r.rolcanlogin, r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolreplication, "
            "r.rolbypassrls, (SELECT setconfig FROM pg_db_role_setting WHERE setrole = r.oid "
            "AND setdatabase = 0), has_table_privilege(r.rolname, 'documents', 'SELECT'), "
            "has_table_privilege(r.rolname, 'documents', 'INSERT'), "
            "has_database_privilege(r.rolname, current_database(), 'CONNECT') "
            "FROM pg_roles r WHERE r.rolname = %s", (settings.reader_role,)).fetchone()
        snap["real reader role"] = "absent" if role is None else f"present, {role}"
    files = sorted(
        f"{p.relative_to(raw_dir)}:{p.stat().st_size}" for p in raw_dir.rglob("*") if p.is_file()
    ) if raw_dir.is_dir() else []
    snap["raw files"] = f"{len(files)} files, md5 {hashlib.md5(chr(10).join(files).encode()).hexdigest()}"
    return snap


def real_raw_dir() -> Path:
    # The run's own RAW_DIR must never be mistaken for the real one.
    p = Path(os.environ.get("RAW_DIR") or settings.raw_dir)
    p = p if p.is_absolute() else ROOT / p
    if SCRATCH in p.parents:
        die("RAW_DIR in this shell points into verification scratch; unset it")
    return p


# ---------------------------------------------------------------- commands

def container_running() -> bool:
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                       capture_output=True, text=True)
    return r.stdout.strip() == "true"


def cmd_launch(a):
    if not PY.exists():
        die("no .venv: run `make setup`")
    started = False
    if not container_running():
        subprocess.run(["make", "db-up"], cwd=ROOT, check=True)
        started = True
    for _ in range(30):
        try:
            admin().close()
            break
        except psycopg.OperationalError:
            time.sleep(1)
    else:
        die("database server does not answer")
    run = a.run or datetime.now().strftime("%m%d%H%M%S")
    if not RUN_RE.fullmatch(run):
        die("--run must match [a-z0-9]{1,30}")
    db = PREFIX + run
    guard(db)
    if (SCRATCH / run).exists() or (EVIDENCE / run).exists():
        die(f"run {run} already exists")
    before = snapshot(real_url(), real_raw_dir())
    raw = SCRATCH / run / "raw"
    raw.mkdir(parents=True)
    (EVIDENCE / run).mkdir(parents=True)
    state = {"run": run, "db": db, "skill": a.skill, "raw_dir": str(raw), "container_started_by_run": started,
             "launched": datetime.now(UTC).isoformat(timespec="seconds")}
    (SCRATCH / run / "run.json").write_text(json.dumps(stored(state), indent=1))  # before any database
    (EVIDENCE / run / "real-before.json").write_text(json.dumps(before, indent=1))
    with admin() as conn:
        create_database(conn, db)
    r = subprocess.run([str(PY), "-m", "ledgerlens.db"], cwd=ROOT, env=env_for(state),
                       capture_output=True, text=True)
    print(r.stdout.strip(), r.stderr.strip())
    if r.returncode:
        die("migrate failed; run cleanup", 1)
    _, rows = query(state, "SELECT (SELECT count(*) FROM documents), (SELECT count(*) FROM watchlist)")
    if rows[0] != (0, 0) or any(raw.iterdir()):
        die("run is not empty after launch", 1)
    (EVIDENCE / run / "run.json").write_text(json.dumps(stored(state), indent=1))
    print(f"skill: {a.skill}")
    print(f"launched run {run}: database {db}, RAW_DIR {raw.relative_to(ROOT)}, empty, migrated")
    print(f"container started by this run: {started}")
    print(f"evidence: {(EVIDENCE / run).relative_to(ROOT)}/")


def cmd_doctor(a):
    state = load(a.run)
    ok = True

    def check(name, passed, detail=""):
        nonlocal ok
        ok &= bool(passed)
        print(f"{'PASS' if passed else 'FAIL'}  {name}  {detail}")

    check("container up", container_running(), CONTAINER)
    try:
        applied = {r[0] for r in query(state, "SELECT name FROM schema_migrations")[1]}
        files = {p.name for p in MIGRATIONS.glob("*.sql")}
        check("connects to run database", True, state["db"])
        check("migrations match files on disk", applied == files,
              f"{len(applied)} applied, {len(files)} on disk, missing {sorted(files - applied)}")
    except psycopg.Error as e:
        check("connects to run database", False, type(e).__name__)
    code = ("from ledgerlens.config import settings as s; from psycopg.conninfo import "
            "conninfo_to_dict as c; import os; print(c(s.database_url)['dbname'], s.raw_dir.resolve());"
            "print('yes' if os.environ.get('SEC_USER_AGENT') else 'no');"
            "print(s.reader_role, 'yes' if s.reader_password else 'no')")
    r = subprocess.run([str(PY), "-c", code], cwd=ROOT, env=env_for(state),
                       capture_output=True, text=True)
    lines = r.stdout.split("\n")
    db, raw = (lines[0].split() + ["?", "?"])[:2]
    ua = lines[1] if len(lines) > 1 else "no"
    role, has_pw = (lines[2].split() + ["?", "?"])[:2] if len(lines) > 2 else ("?", "?")
    check("app's active database is the run's", db == state["db"], db)
    check("app's RAW_DIR is the run's scratch folder", Path(raw) == Path(state["raw_dir"]).resolve(),
          raw.replace(str(ROOT), "."))
    check("run database is not the real one", state["db"] != conninfo_to_dict(real_url())["dbname"])
    check("SEC_USER_AGENT set", ua == "yes", ua)
    check("app's reader role is the run's throwaway one, not the real one",
          role == role_for(state["run"]) and role != settings.reader_role,
          f"{role}, password set: {has_pw}")
    cached = any((ROOT / "data/models").glob("models--*bge-small-en-v1.5*"))
    print(f"INFO  embedding model cached for index and search: {'yes' if cached else 'no (first use '
          'downloads it, needs the network)'}")
    _, rows = query(state, " UNION ALL ".join(f"SELECT '{t}', count(*) FROM {t}"
                                              for t in SNAPSHOT_TABLES))
    print("state: " + ", ".join(f"{t}={n}" for t, n in rows))
    sys.exit(0 if ok else 1)


def redact(text: str) -> str:
    return text.replace(str(ROOT), ".").replace(str(Path.home()), "~")


def cmd_run(a):
    state = load(a.run)
    args = [x for x in a.args if x != "--"]
    SCRATCH.mkdir(parents=True, exist_ok=True)
    lock = open(SCRATCH / ".cli.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        die("another ledgerlens command of a verify run is running; one at a time (SEC limits)")
    started = datetime.now(UTC).isoformat(timespec="seconds")
    r = subprocess.run([str(PY), "-m", "ledgerlens", *args], cwd=ROOT, env=env_for(state),
                       capture_output=True, text=True)
    # Tracebacks carry absolute paths: keep the home directory out of evidence.
    r.stdout, r.stderr = (redact(x) for x in (r.stdout, r.stderr))
    cmd = "python -m ledgerlens " + " ".join(args)
    checks = run_checks(a, r)
    text = (f"feature: {a.feature}\nstep: {a.step}\n$ {cmd}\nstarted: {started}\n"
            f"exit code: {r.returncode}\n--- stdout ---\n{r.stdout}--- stderr ---\n{r.stderr}")
    shown = cmd if len(cmd) <= 300 else cmd[:300] + " ..."
    print(f"$ {shown}\nexit code: {r.returncode}\n{r.stdout}{r.stderr}", end="")
    if checks:
        text += "--- checks ---\n" + "\n".join(checks) + "\n"
        print("\n".join(checks))
    write_evidence(state, a.feature, a.step, text, command=cmd, exit_code=r.returncode)
    if "blocked by SEC" in r.stdout + r.stderr:
        print("STOP: SEC is blocking this client. Do not retry for at least 10 minutes.",
              file=sys.stderr)
    if checks:  # expectations given: the verdict decides, an expected non-zero exit is a pass
        sys.exit(1 if any(c.startswith("FAIL") for c in checks) else 0)
    sys.exit(r.returncode)


def run_checks(a, r) -> list[str]:
    """Expectations given to `run` (`--expect-exit`, `--expect`, `--expect-not`, `--expect-rank`,
    `--expect-count`), as PASS/FAIL lines plus a RESULT line. Empty when none were given."""
    out = r.stdout + r.stderr
    checks = []

    def check(ok, what):
        checks.append(f"{'PASS' if ok else 'FAIL'}  {what}")

    if a.expect_exit is not None:
        check(r.returncode == a.expect_exit, f"exit code is {a.expect_exit} (got {r.returncode})")
    for t in a.expect or []:
        check(t in out, f"output contains {t!r}")
    for t in a.expect_not or []:
        check(t not in out, f"output does not contain {t!r}")
    # results of `search` are the blocks that start at a line "N. "
    results = re.split(r"(?m)^(?=\d+\. )", r.stdout)[1:]
    for spec in a.expect_rank or []:
        n, _, t = spec.partition(":")
        got = next((x for x in results if x.startswith(f"{n}. ")), "")
        check(t in got, f"result {n} contains {t!r}")
    for spec in a.expect_count or []:
        pattern, _, n = spec.rpartition("=")
        found = len(re.findall(pattern, r.stdout, re.M))
        check(found == int(n), f"lines matching /{pattern}/: {found} (expected {n})")
    if checks:
        checks.append("RESULT: " + ("FAIL" if any(c.startswith("FAIL") for c in checks) else "PASS"))
    return checks


def cmd_sql(a):
    state = load(a.run)
    cols, rows = query(state, a.sql)
    out = table(cols, rows)
    print(out)
    write_evidence(state, a.feature, a.step, f"feature: {a.feature}\nstep: {a.step}\n"
                   f"sql: {a.sql}\n--- result ---\n{out}\n")


def cmd_check_raw(a):
    """Every stored document has its original in RAW_DIR, under its sha256, with that content."""
    state = load(a.run)
    raw = Path(state["raw_dir"])
    _, docs = query(state, "SELECT id, sha256, storage_path FROM documents "
                           "WHERE status IN ('downloaded','parsed') OR storage_path IS NOT NULL")
    bad, stored = [], set()
    for doc_id, sha, path in docs:
        stored.add(path)
        f = raw / path
        if not (f.is_file() and hashlib.sha256(f.read_bytes()).hexdigest() == sha
                and Path(path).name.startswith(sha) and Path(path).parent.name == sha[:2]):
            bad.append(f"document {doc_id}: {path} missing or not matching sha256 {sha}")
    on_disk = {p.relative_to(raw).as_posix() for p in raw.rglob("*") if p.is_file()}
    extra = sorted(on_disk - stored)
    lines = [f"{len(docs)} documents with an original, {len(stored)} distinct files, "
             f"{len(on_disk)} files in RAW_DIR"] + bad + [f"unreferenced file: {p}" for p in extra]
    out = "\n".join(lines) + f"\n{'FAIL' if bad or extra else 'PASS'}"
    print(out)
    write_evidence(state, a.feature, a.step, out + "\n")
    sys.exit(1 if bad or extra else 0)


def cmd_tamper(a):
    """Corrupt (or restore) one scratch original, like a damaged disk."""
    state = load(a.run)
    _, rows = query(state, "SELECT storage_path, sha256 FROM documents WHERE id = %s", (a.doc_id,))
    if not rows or not rows[0][0]:
        die(f"document {a.doc_id} has no stored original")
    path, sha = Path(state["raw_dir"]) / rows[0][0], rows[0][1]
    mark = b"\n<!-- tampered by verify-ledgerlens -->"
    data = path.read_bytes()
    if a.restore:
        if not data.endswith(mark):
            die("file is not tampered")
        path.write_bytes(data[: -len(mark)])
    else:
        path.write_bytes(data + mark)
    ok = hashlib.sha256(path.read_bytes()).hexdigest() == sha
    print(f"document {a.doc_id}: {'restored' if a.restore else 'tampered'}; "
          f"file {'matches' if ok else 'does not match'} its stored sha256")
    write_evidence(state, a.feature, a.step, f"{'restore' if a.restore else 'tamper'} document "
                   f"{a.doc_id}; matches stored sha256: {ok}\n")


def norm(text: str) -> str:
    return " ".join(text.split())


def displayed_value(el) -> tuple[Decimal, str]:
    """What an inline XBRL number element shows, with its format, scale and sign applied. Done
    here on purpose, not with the app's reader, so the check does not agree with itself."""
    text = norm("".join(el.itertext()))
    fmt = (el.get("format") or "").rpartition(":")[2].replace("-", "").lower()
    if fmt in ("fixedzero", "zerodash"):
        number = Decimal(0)
    elif fmt in ("numcommadecimal", "numspacecomma"):
        number = Decimal(re.sub(r"[. \xa0]", "", text).replace(",", "."))
    elif fmt in ("", "numdotdecimal", "numspacedot"):
        number = Decimal(re.sub(r"[, \xa0]", "", text))
    else:
        raise InvalidOperation(fmt)
    number = number.scaleb(int(el.get("scale") or 0))
    sign = el.get("sign")
    if sign == "-":
        number = -number
    detail = f"{text} x 10^{el.get('scale') or 0}" + (f", sign {sign}" if sign else "")
    return number, detail


def row_field(el, tag: str) -> str | None:
    """The value of a Form 4 row's field (its `value` child, or its own text), None if blank."""
    found = el.xpath(f".//*[local-name()='{tag}']")
    if not found:
        return None
    value = found[0].xpath("./*[local-name()='value']")
    text = "".join((value[0] if value else found[0]).itertext()).strip()
    return text or None


def as_decimal(text: str | None) -> Decimal | None:
    try:
        return None if text is None else Decimal(text)
    except InvalidOperation:
        return None


def cmd_trace(a):
    """Follow a stored figure, insider trade or search passage back to its place in the original
    file."""
    state = load(a.run)
    if a.kind == "figure":
        cols = "f.id, f.concept, f.value, f.unit, f.period_end, f.block_id"
        if a.id:
            sql, params = f"SELECT {cols} FROM figures f WHERE f.id = %s", (a.id,)
        else:
            sql = (f"SELECT {cols} FROM current_figures f JOIN documents d ON d.id = f.document_id "
                   "WHERE d.doc_type = %s AND f.method = 'xbrl' AND (%s::text IS NULL "
                   "OR f.concept = %s) ORDER BY f.published_at DESC, f.id LIMIT 1")
            params = (a.doc_type, a.concept, a.concept)
        label = "figure"
    elif a.kind == "trade":
        cols = ("t.id, t.insider_name, t.code, t.acquired_disposed, t.shares, t.price, "
                "t.shares_after, t.trade_date, t.block_id")
        sql = f"SELECT {cols} FROM insider_trades t WHERE " + (
            "t.id = %s" if a.id else "NOT t.is_holding ORDER BY t.id LIMIT 1")
        params = (a.id,) if a.id else ()
        label = "insider trade"
    else:
        cols = "p.id, p.seq, p.text, p.block_id"
        if not (a.id or a.like):
            die("trace passage needs --id or --like")
        like = "%" + re.sub(r"([\\%_])", r"\\\1", a.like or "") + "%"
        sql = (f"SELECT {cols} FROM passages p JOIN blocks b ON b.id = p.block_id JOIN documents d "
               "ON d.id = b.document_id WHERE " + ("p.id = %s" if a.id else
               "p.text ILIKE %s AND (%s::text IS NULL OR d.doc_type = %s) ORDER BY p.id LIMIT 1"))
        params = (a.id,) if a.id else (like, a.doc_type_filter, a.doc_type_filter)
        label = "passage"
    cols, rows = query(state, sql, params)
    if not rows:
        die(f"no {a.kind} found")
    rec = dict(zip(cols, rows[0], strict=True))
    _, b = query(state, "SELECT b.seq, b.kind, b.anchor, b.section, b.text, d.id, d.doc_type, "
                        "d.url, d.filing_ref, d.sha256, d.storage_path FROM blocks b JOIN "
                        "documents d ON d.id = b.document_id WHERE b.id = %s", (rec["block_id"],))
    seq, kind, anchor, section, text, doc_id, doc_type, url, ref, sha, path = b[0]
    shown = {k: (v if k != "text" else norm(v)[:120]) for k, v in rec.items()}
    lines = [f"{label}: {shown}",
             f"block {rec['block_id']}: seq {seq}, kind {kind}, anchor {anchor}, section {section}",
             f"document {doc_id}: {doc_type}, filing {ref}, {url}",
             f"stored original: {path} (sha256 {sha})"]
    problems = []
    content = (Path(state["raw_dir"]) / path).read_bytes()
    if hashlib.sha256(content).hexdigest() != sha:
        problems.append("original does not match its sha256")
    try:
        el = resolve_anchor(content, anchor)
    except LookupError as e:
        problems.append(str(e))
        el = None
    if el is not None:
        el_text = norm("".join(el.itertext()))
        lines.append(f"anchor resolves to <{el.tag.rpartition('}')[2]}> in the original file; "
                     f"its text: {el_text[:200]!r}")
        lines.append(f"stored block text: {norm(text)[:200]!r}")
        if a.kind == "figure" and kind == "fact":
            if norm(text) != el_text:
                problems.append("fact block text differs from the element's text")
            name = (el.get("name") or "").split(":")[-1]
            lines.append(f"element's XBRL name: {el.get('name')}  (figure concept {rec['concept']})")
            if name != rec["concept"].split(":")[-1]:
                problems.append("element's concept differs from the figure's")
            try:
                value, detail = displayed_value(el)
                lines.append(f"element shows {detail} = {value:f}; figure value {rec['value']:f}")
                if rec["value"] != value:
                    problems.append(f"figure value {rec['value']:f} differs from the element's "
                                    f"value {value:f} (scale and sign applied)")
            except InvalidOperation:
                lines.append("element text is not a number this check understands: value not "
                             "compared")
        elif a.kind == "trade":
            # A trade's block is a rendered table of the row; its anchor is the row element.
            checks = {"shares": as_decimal(row_field(el, "transactionShares")),
                      "price": as_decimal(row_field(el, "transactionPricePerShare")),
                      "shares_after": as_decimal(row_field(el, "sharesOwnedFollowingTransaction")),
                      "code": row_field(el, "transactionCode"),
                      "acquired_disposed": row_field(el, "transactionAcquiredDisposedCode")}
            day = row_field(el, "transactionDate")
            checks["trade_date"] = day[:10] if day else None
            for field, found in checks.items():
                stored = rec[field].isoformat() if field == "trade_date" and rec[field] else rec[field]
                lines.append(f"{field}: stored {stored}; element {found}")
                if stored != found:
                    problems.append(f"{field} stored {stored} but the element says {found}")
        elif a.kind == "passage":
            if rec["text"] not in text:
                problems.append("passage text is not an exact part of its block's text")
            words = {w for w in rec["text"].replace("|", " ").split()}
            missing = sorted(words - set(el_text.replace("|", " ").split()))
            lines.append(f"passage words missing from the element: {missing[:5] or 'none'}")
            if missing:
                problems.append("passage words not found in the element in the original file")
        else:
            lines.append("figure is not a fact block: only the anchor was resolved")
    lines.append("RESULT: " + ("FAIL: " + "; ".join(problems) if problems else "PASS"))
    out = "\n".join(lines)
    print(out)
    write_evidence(state, a.feature, a.step, out + "\n")
    sys.exit(1 if problems else 0)


def seed_document(state, file, doc_type, *, name="Sample Co", ticker=None, cik=None,
                  published=None, period_end=None, title=None, url=None) -> int:
    """Store a local file as a downloaded document, as `download` would. With a ticker the company
    is created once (with its cik and a watchlist row) and reused. Returns the document id."""
    data = Path(file).read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    rel = f"{sha[:2]}/{sha}{Path(file).suffix.lower()}"
    dest = Path(state["raw_dir"]) / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    ctype = "text/xml" if dest.suffix == ".xml" else "text/html"
    with psycopg.connect(run_url(state["db"])) as conn:
        e = None
        if ticker:
            row = conn.execute("SELECT entity_id FROM entity_identifiers WHERE scheme = 'ticker' "
                               "AND value = %s", (ticker,)).fetchone()
            e = row[0] if row else None
        if e is None:
            e = conn.execute("INSERT INTO entities (kind, name, country) VALUES ('company', %s, "
                             "'US') RETURNING id", (name,)).fetchone()[0]
            if ticker:
                conn.execute("INSERT INTO entity_identifiers VALUES (%s, 'ticker', %s)", (e, ticker))
                if cik:
                    conn.execute("INSERT INTO entity_identifiers VALUES (%s, 'cik', %s)", (e, cik))
                conn.execute("INSERT INTO watchlist (entity_id, backfill_years) VALUES (%s, 1)", (e,))
        doc_id = conn.execute(
            "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, doc_type, title, "
            "url, published_at, period_end, sha256, storage_path, content_type, fetched_at, status) "
            "VALUES (%s, 'sample', %s, %s, %s, %s, %s, coalesce(%s::timestamptz, now()), %s, %s, "
            "%s, %s, now(), 'downloaded') RETURNING id",
            (e, sha, "sample-" + sha[:8], doc_type, title, url or "file://" + Path(file).name,
             published, period_end, sha, rel, ctype)).fetchone()[0]
    return doc_id


def cmd_seed_sample(a):
    """Offline fallback: store a local file as a downloaded document, as `download` would.
    Proves only process and trace, not watch, discover or download."""
    state = load(a.run)
    seed_document(state, a.file, a.doc_type, name=a.name, ticker=a.ticker, cik=a.cik,
                  published=a.published, period_end=a.period_end, title=a.title, url=a.url)
    print(f"seeded {a.doc_type} {Path(a.file).name} as a downloaded document (SEEDED, not fetched)")


def cmd_seed_corpus(a):
    """Seed the fictional fixture filings (fixtures/corpus.json) as downloaded documents. Run
    `process` afterwards: the real reader turns them into blocks, figures and trades."""
    state = load(a.run)
    corpus = json.loads((FIXTURES / "corpus.json").read_text())
    lines = []
    for d in corpus["documents"]:
        c = corpus["companies"][d["ticker"]]
        doc_id = seed_document(state, FIXTURES / d["file"], d["doc_type"], name=c["name"],
                               ticker=d["ticker"], cik=c["cik"], published=d["published"],
                               period_end=d.get("period_end"), title=d["title"], url=d["url"])
        lines.append(f"document {doc_id}: {d['ticker']} {d['doc_type']} {d['file']} published "
                     f"{d['published'][:10]}")
    out = "\n".join(lines) + f"\nseeded {len(lines)} fixture documents (SEEDED, not fetched)"
    print(out)
    write_evidence(state, a.feature, a.step, out + "\n")


CORRUPTIBLE = {"figures": ("value",), "insider_trades": ("price", "shares"), "passages": ("text",)}


def cmd_corrupt(a):
    """Negative control: change one stored value in the run database (never the real one), so a
    check that compares it with the original file must fail. `--restore` puts the old value back."""
    state = load(a.run)
    guard(state["db"])
    if a.field not in CORRUPTIBLE.get(a.table, ()):
        die(f"can corrupt only {CORRUPTIBLE}")
    memo = SCRATCH / state["run"] / f"corrupt-{a.table}-{a.id}-{a.field}.json"
    with psycopg.connect(run_url(state["db"])) as conn:
        old = conn.execute(f"SELECT {a.field} FROM {a.table} WHERE id = %s", (a.id,)).fetchone()
        if old is None:
            die(f"no {a.table} row {a.id}")
        if a.restore:
            if not memo.exists():
                die("nothing to restore")
            new = json.loads(memo.read_text())["old"]
        else:
            if memo.exists():
                die("already corrupted; restore it first")
            if a.value is None:
                die("--value is required")
            memo.write_text(json.dumps({"old": str(old[0])}))
            new = a.value
        conn.execute(f"UPDATE {a.table} SET {a.field} = %s WHERE id = %s",
                     (Decimal(new) if a.field != "text" else new, a.id))
        if a.restore:
            memo.unlink()
    msg = (f"{a.table} {a.id}.{a.field}: {'restored' if a.restore else 'corrupted'}; "
           f"was {str(old[0])[:60]!r}, now {str(new)[:60]!r}")
    print(msg)
    write_evidence(state, a.feature, a.step, msg + "\n")


def cmd_reader_setup(a):
    """Create the run's throwaway reader role with the app's own `setup-reader` (verify-mcp)."""
    state = load(a.run)
    role = role_for(state["run"])
    guard_role(role)
    if not state.get("reader_password"):
        state["reader_password"] = secrets.token_hex(16)  # kept in scratch run.json only
        (SCRATCH / state["run"] / "run.json").write_text(json.dumps(stored(state), indent=1))
    r = subprocess.run([str(PY), "-m", "ledgerlens", "setup-reader"], cwd=ROOT, env=env_for(state),
                       capture_output=True, text=True)
    out, err = (redact(x).replace(state["reader_password"], "<password>") for x in (r.stdout, r.stderr))
    _, rows = query(state, "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, "
                           "rolbypassrls FROM pg_roles WHERE rolname = %s", (role,))
    text = (f"feature: {a.feature}\nstep: {a.step}\n$ python -m ledgerlens setup-reader "
            f"(role {role}, password generated and kept out of evidence)\nexit code: "
            f"{r.returncode}\n--- stdout ---\n{out}--- stderr ---\n{err}"
            f"--- role flags (login, super, createdb, createrole, replication, bypassrls) ---\n"
            f"{rows}\n")
    print(text, end="")
    write_evidence(state, a.feature, a.step, text, exit_code=r.returncode)
    sys.exit(r.returncode)


def cmd_guard(a):
    try:
        (guard_role if a.role else guard)(a.name)
    except ValueError as e:
        print(f"REFUSED: {e}")
        sys.exit(3)
    print(f"allowed: {a.name}")


def leftover_servers(state: dict) -> list[int]:
    """Processes of MCP servers this run started (recorded by verify-mcp) that are still alive."""
    path = SCRATCH / state["run"] / "mcp-pids.json"
    alive = []
    for pid in json.loads(path.read_text()) if path.exists() else []:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
        if "ledgerlens mcp" in r.stdout:
            alive.append(pid)
    return alive


def cmd_cleanup(a):
    state = load(a.run)
    run = state["run"]
    out = EVIDENCE / run
    role = role_for(run)
    for pid in leftover_servers(state):  # only pids this run recorded, checked to be an mcp server
        os.kill(pid, 15)
        print(f"killed leftover MCP server process {pid}")
    left = leftover_servers(state)
    after = snapshot(real_url(), real_raw_dir())
    (out / "real-after.json").write_text(json.dumps(after, indent=1))
    before = json.loads((out / "real-before.json").read_text())
    diff = [f"{k}: before {before[k]}; after {after[k]}" for k in before if before[k] != after[k]]
    report = "real data unchanged: " + ("YES (watchlist, entities, documents, blocks, figures, "
                                        "insider_trades, quarantine, data/raw listing, real reader "
                                        "role)" if not diff else "NO\n" + "\n".join(diff))
    (out / "real-unchanged.txt").write_text(report + "\n")
    print(report)
    guard_role(role)
    with admin() as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (state["db"],)).fetchone():
            with psycopg.connect(make_conninfo(real_url(), dbname=state["db"]), autocommit=True) as d:
                if d.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                    d.execute(f'DROP OWNED BY "{role}"')
        drop_database(conn, state["db"])
        conn.execute(f'DROP ROLE IF EXISTS "{role}"')
    with admin() as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s",
                              (state["db"],)).fetchone()
        role_left = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    shutil.rmtree(SCRATCH / run)  # run id comes from a run.json found under SCRATCH
    if [p.name for p in SCRATCH.iterdir()] == [".cli.lock"]:
        shutil.rmtree(SCRATCH)
    print(f"dropped database {state['db']}: {'no' if exists else 'yes'}; dropped role {role}: "
          f"{'no' if role_left else 'yes'}; MCP server processes left: {len(left)}; scratch "
          f"removed; evidence kept in {out.relative_to(ROOT)}/")
    if state["container_started_by_run"]:
        print(f"note: this run started {CONTAINER}; it is left running (shared)")
    sys.exit(3 if diff or exists or role_left or left else 0)


def cmd_scan(a):
    """Look for the contact details in .env, the home path and the user name in files. Prints
    file names only, never the values."""
    needles = {str(Path.home()), Path.home().name}
    ua = os.environ.get("SEC_USER_AGENT") or ""
    needles |= set(re.findall(r"[\w.+-]+@[\w.-]+", ua))
    needles |= {w for w in re.split(r"[\s@]", ua) if len(w) > 3 and w.lower() != "ledgerlens"}
    needles.discard("")
    hits = []
    for base in (ROOT / b for b in a.paths):
        for p in ([base] if base.is_file() else base.rglob("*")):
            if p.is_file() and p.suffix != ".pyc" and "__pycache__" not in p.parts:
                data = p.read_text(errors="ignore")
                hits += [str(p.relative_to(ROOT)) for n in needles if n in data]
    print("leaks found in: " + ", ".join(sorted(set(hits))) if hits else
          f"clean: {len(needles)} sensitive strings absent from {', '.join(a.paths)}")
    sys.exit(1 if hits else 0)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--run", help="run id; optional when exactly one run exists")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *args, feature=False):
        s = sub.add_parser(name)
        if feature:
            s.add_argument("--feature", required=True)
            s.add_argument("--step", required=True)
        for x in args:
            s.add_argument(*x[0], **x[1])
        s.set_defaults(fn=fn)
        return s

    add("launch", cmd_launch, (["--skill"], {"default": "verify-ledgerlens"}))
    add("doctor", cmd_doctor)
    add("run", cmd_run, (["--expect-exit"], {"type": int}), (["--expect"], {"action": "append"}),
        (["--expect-not"], {"action": "append"}), (["--expect-rank"], {"action": "append"}),
        (["--expect-count"], {"action": "append"}), (["args"], {"nargs": argparse.REMAINDER}),
        feature=True)
    add("sql", cmd_sql, (["sql"], {}), feature=True)
    add("check-raw", cmd_check_raw, feature=True)
    add("tamper", cmd_tamper, (["doc_id"], {"type": int}),
        (["--restore"], {"action": "store_true"}), feature=True)
    add("trace", cmd_trace, (["kind"], {"choices": ["figure", "trade", "passage"]}),
        (["--id"], {"type": int}), (["--doc-type"], {"default": "10-Q"}),
        (["--concept"], {}), (["--like"], {"help": "passage: text it contains"}),
        (["--doc-type-filter"], {"help": "passage: only documents of this type"}), feature=True)
    add("corrupt", cmd_corrupt, (["table"], {"choices": list(CORRUPTIBLE)}), (["id"], {"type": int}),
        (["--field"], {"required": True}), (["--value"], {}),
        (["--restore"], {"action": "store_true"}), feature=True)
    add("seed-sample", cmd_seed_sample, (["file"], {}), (["--doc-type"], {"required": True}),
        (["--name"], {"default": "Sample Co"}), (["--ticker"], {}), (["--cik"], {}),
        (["--published"], {"help": "ISO timestamp with zone"}), (["--period-end"], {}),
        (["--title"], {}), (["--url"], {}))
    add("seed-corpus", cmd_seed_corpus, feature=True)
    add("reader-setup", cmd_reader_setup, feature=True)
    add("guard", cmd_guard, (["name"], {}), (["--role"], {"action": "store_true"}))
    add("cleanup", cmd_cleanup)
    add("scan", cmd_scan, (["paths"], {"nargs": "+"}))
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

import hashlib
import json
from collections import defaultdict
from dataclasses import fields
from itertools import count

import psycopg
from psycopg.types.json import Jsonb

from ledgerlens.config import settings
from ledgerlens.reader import read_form4, read_html
from ledgerlens.validator import Flag, Invalid, validate

FORM4_TYPES = ("4", "4/A")
ANNUAL_EXHIBIT = "EX-13"
REDO_FAILED = "redo failed, earlier data kept: "
MISSING_STOP = 5  # this many originals missing before any is found: the folder is wrong
MESSAGE_CHARS = 300
CLAIM = """
SELECT id, entity_id, doc_type, storage_path, sha256, published_at, status FROM documents
WHERE (published_at, id) > (%(published_at)s::timestamptz, %(id)s)
  AND (status = 'downloaded'
       OR (%(redo)s AND (status = 'parsed' OR (status = 'failed' AND storage_path IS NOT NULL))))
ORDER BY published_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
"""


class _Failed(Exception):
    def __init__(self, stage: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage


def process_pending(
    conn: psycopg.Connection, limit: int | None = None, redo: bool = False
) -> tuple[dict[str, int], dict[int, str]]:
    """Read downloaded documents, oldest published first, and store their blocks, figures and
    insider trades. Returns (counts, {document id: error}).

    Each document is claimed with FOR UPDATE SKIP LOCKED and written in one transaction,
    committed on its own (this also commits anything the caller had pending on `conn`). A
    document that cannot be read or validated is marked failed with a quarantine row, and the
    rest go on. `limit` caps the documents tried. `redo` also takes parsed documents and those
    that failed here (never download failures) and replaces their blocks, figures, trades and
    unresolved quarantine rows. If a redo cannot read a parsed document, that document keeps
    all its data and status 'parsed': the failure goes in last_error and in one quarantine row
    (replaced by the next failed redo, removed by a successful one).

    An error caused by one document, in reading, validating or storing it, fails only that
    document and the run goes on. Environment problems stop the run, roll back the document
    being written and mark nothing: a missing raw folder, lost connection, disk or memory
    (OSError, MemoryError, database errors other than bad data, constraint and size ones). A
    missing original is reported in the failures but its status is left alone; if the first
    MISSING_STOP documents are all missing the folder is probably wrong and the run stops. An
    EX-13 is read together with the 10-K of its filing; without that original it is reported
    and left alone too.
    """
    raw_dir = settings.raw_dir
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"RAW_DIR {raw_dir} is not a folder: check RAW_DIR")
    found_any = False
    missing = 0
    counts = dict.fromkeys(("documents", "blocks", "figures", "trades", "quarantined"), 0)
    failures: dict[int, str] = {}
    after = {"published_at": "-infinity", "id": 0, "redo": redo}
    tried = 0
    while limit is None or tried < limit:
        row = conn.execute(CLAIM, after).fetchone()
        if row is None:
            break
        tried += 1
        doc_id, entity_id, doc_type, path, sha256, published_at, state = row
        after |= {"published_at": published_at, "id": doc_id}
        try:
            content = (raw_dir / path).read_bytes()
        except FileNotFoundError:
            if not found_any:
                missing += 1
                if missing >= MISSING_STOP:
                    raise FileNotFoundError(
                        f"the first {missing} documents have no original under {raw_dir}: is "
                        "RAW_DIR the folder they were downloaded to? If it is, fetch the "
                        "originals again with `download --repair`"
                    ) from None
            failures[doc_id] = (
                f"original file is missing ({path}); fetch it again with `download --repair`"
            )
            conn.commit()
            continue
        found_any = True
        extra = ()
        if doc_type.partition(".")[0] == ANNUAL_EXHIBIT:
            main = _main_original(conn, raw_dir, doc_id)
            if main is None:
                failures[doc_id] = (
                    "the original of the 10-K it belongs to is not available; run `download` (or "
                    "`download --repair`), then `process` again"
                )
                conn.commit()
                continue
            extra = (main,)
        try:
            if hashlib.sha256(content).hexdigest() != sha256:
                raise _Failed("reader", "file does not match its stored sha256")
            parsed = _guarded(
                "reader", (read_form4 if doc_type in FORM4_TYPES else read_html), content, *extra
            )
            figures, trades, flags = _guarded("validator", validate, doc_type, parsed)
            with conn.transaction():  # rolled back as a whole if anything in it fails
                _guarded("writer", _write, conn, doc_id, entity_id, parsed, figures, trades, flags)
        except _Failed as e:
            message = str(e)
            with conn.transaction():
                if state == "parsed":  # keep what the last good run stored
                    message = REDO_FAILED + message
                    conn.execute(
                        "DELETE FROM quarantine WHERE document_id = %s AND resolved_at IS NULL "
                        "AND reason LIKE %s",
                        (doc_id, REDO_FAILED + "%"),
                    )
                    new_state = "parsed"
                else:
                    _clear(conn, doc_id)
                    new_state = "failed"
                conn.execute(
                    "UPDATE documents SET status = %s, last_error = %s WHERE id = %s",
                    (new_state, message, doc_id),
                )
                _quarantine(conn, doc_id, {}, [Flag(e.stage, message)])
            failures[doc_id] = message
            counts["quarantined"] += 1
        else:
            counts["documents"] += 1
            counts["blocks"] += len(parsed.blocks)
            counts["figures"] += len(figures)
            counts["trades"] += len(trades)
            counts["quarantined"] += len(flags)
        conn.commit()
    return counts, failures


def _main_original(conn: psycopg.Connection, raw_dir, doc_id: int) -> bytes | None:
    """The 10-K of the filing that exhibit `doc_id` belongs to, or None if it is not stored
    intact."""
    row = conn.execute(
        "SELECT m.storage_path, m.sha256 FROM documents d JOIN documents m "
        "ON m.entity_id = d.entity_id AND m.source = d.source AND m.filing_ref = d.filing_ref "
        "WHERE d.id = %s AND m.doc_type LIKE '10-K%%' AND m.storage_path IS NOT NULL",
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        content = (raw_dir / row[0]).read_bytes()
    except FileNotFoundError:
        return None
    return content if hashlib.sha256(content).hexdigest() == row[1] else None


def _guarded(stage: str, step, *args):
    """step(*args), with an error caused by the document turned into _Failed for `stage`."""
    try:
        return step(*args)
    except Invalid as e:
        raise _Failed(stage, str(e)) from None
    except Exception as e:
        if not _caused_by_document(e):
            raise
        raise _Failed(stage, _describe(e)) from None


def _caused_by_document(e: Exception) -> bool:
    """False for problems of the environment: disk, memory, connection, server or our own SQL.
    Bad data, constraint and size errors from the database are the document's."""
    if isinstance(e, psycopg.Error):
        return isinstance(
            e, (psycopg.DataError, psycopg.IntegrityError, psycopg.errors.ProgramLimitExceeded)
        )
    return not isinstance(e, (MemoryError, OSError))


def _describe(e: Exception) -> str:
    """One short line, without the document's text that database messages carry in DETAIL."""
    text = (e.diag.message_primary if isinstance(e, psycopg.Error) else None) or str(e)
    lines = text.replace("\x00", "").splitlines()
    return f"{type(e).__name__}: {lines[0] if lines else ''}"[:MESSAGE_CHARS]


def _write(conn, doc_id, entity_id, parsed, figures, trades, flags) -> None:
    _clear(conn, doc_id)
    _store(conn, doc_id, entity_id, parsed, figures, trades, flags)
    conn.execute(
        "UPDATE documents SET status = 'parsed', last_error = NULL, indexed_at = NULL "
        "WHERE id = %s",
        (doc_id,),
    )


def _clear(conn: psycopg.Connection, doc_id: int) -> None:
    """Remove what an earlier run stored. Blocks take their figures, trades and passages along."""
    conn.execute("DELETE FROM blocks WHERE document_id = %s", (doc_id,))
    conn.execute("DELETE FROM quarantine WHERE document_id = %s AND resolved_at IS NULL", (doc_id,))


def _store(conn, doc_id, entity_id, parsed, figures, trades, flags) -> None:
    nth = defaultdict(lambda: count(1))  # blocks of one element share its anchor: number them
    _insert(
        conn,
        "blocks",
        [
            {k: Jsonb(v) if k == "table_data" and v is not None else v for k, v in vars(b).items()}
            | {"document_id": doc_id, "anchor_n": next(nth[b.anchor])}
            for b in parsed.blocks
        ],
    )
    block_ids = dict(conn.execute("SELECT seq, id FROM blocks WHERE document_id = %s", (doc_id,)))
    # entity_id comes from the document, never from the reader: the schema does not enforce it.
    _insert(
        conn,
        "figures",
        [
            _with_block(vars(f) | {"dimensions": Jsonb(f.dimensions)}, block_ids, entity_id)
            for f in figures
        ],
    )
    _insert(conn, "insider_trades", [_with_block(vars(t), block_ids, entity_id) for t in trades])
    _quarantine(conn, doc_id, block_ids, flags)


def _with_block(record: dict, block_ids: dict[int, int], entity_id: int) -> dict:
    record = dict(record)
    return record | {"block_id": block_ids[record.pop("block_seq")], "entity_id": entity_id}


def _quarantine(conn, doc_id: int, block_ids: dict[int, int], flags: list[Flag]) -> None:
    _insert(
        conn,
        "quarantine",
        [
            {
                "document_id": doc_id,
                "block_id": block_ids.get(flag.block_seq),
                "stage": flag.stage,
                "reason": flag.reason,
                "payload": None if flag.record is None else _payload(flag.record),
            }
            for flag in flags
        ],
    )


def _payload(record) -> Jsonb:
    return Jsonb({f.name: getattr(record, f.name) for f in fields(record)}, dumps=_dumps)


def _dumps(obj) -> str:
    return json.dumps(obj, default=str)


def _insert(conn: psycopg.Connection, table: str, records: list[dict]) -> None:
    if not records:
        return
    cols = list(records[0])
    conn.cursor().executemany(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
        [[r[c] for c in cols] for r in records],
    )

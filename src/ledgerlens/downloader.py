import hashlib
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg

from ledgerlens.config import settings
from ledgerlens.edgar.client import BLOCKING_STATUSES, ResponseTooBig, is_block_page

MAX_ATTEMPTS = 5
BACKOFF = timedelta(minutes=5)  # doubles with every failed attempt
BLOCK_PAUSE = timedelta(minutes=10)
PERMANENT_STATUSES = (404, 410)
OUTAGE_STOP = 3  # connection errors or 5xx answers in a row that stop the run
REPAIR_MISSING_LIMIT = 0.5  # more missing originals than this share: RAW_DIR is probably wrong


class _Blocked(Exception):
    def __init__(self, reason: str, retry_after: timedelta = timedelta(0)) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class _Permanent(Exception):
    pass


class _Transient(Exception):
    """`outage`: looks like SEC or the network being down. `counted`: uses up an attempt."""

    def __init__(self, reason: str, outage: bool = False, counted: bool = True) -> None:
        super().__init__(reason)
        self.outage = outage
        self.counted = counted


def download_pending(
    conn: psycopg.Connection, client, limit: int | None = None
) -> tuple[int, dict[int, str]]:
    """Fetch due queued EDGAR documents, newest first. Returns (downloaded, {document id: error}).

    `limit` caps the documents tried, failures included. Each document is claimed with
    FOR UPDATE SKIP LOCKED and committed on its own; this also commits anything the caller
    had pending on `conn`. Fetch problems are recorded on the row and retried later with
    backoff. If SEC blocks us (403, 429, block page) the run stops, that row waits at least
    10 minutes and the attempt is not counted. A connection error does not use up an attempt
    either (the row waits 5 minutes); an HTTP 5xx does. OUTAGE_STOP of these in a row stop the
    run and leave the rest queued. A file over the size limit fails at once. Local errors
    (disk, database) are raised.
    """
    downloaded, failures, tried, streak = 0, {}, 0, 0
    while limit is None or tried < limit:
        row = conn.execute(
            "SELECT id, url, attempts FROM documents "
            "WHERE source = 'edgar' AND status = 'queued' AND next_attempt_at <= now() "
            "ORDER BY published_at DESC, id LIMIT 1 FOR UPDATE SKIP LOCKED"
        ).fetchone()
        if row is None:
            break
        tried += 1
        doc_id, url, attempts = row
        try:
            response = _fetch(client, url)
        except _Blocked as e:
            conn.execute(
                "UPDATE documents SET last_error = %s, next_attempt_at = now() + %s WHERE id = %s",
                (str(e), max(BLOCK_PAUSE, e.retry_after), doc_id),
            )
            conn.commit()
            failures[doc_id] = str(e)
            break
        except (_Permanent, _Transient) as e:
            counted = not isinstance(e, _Transient) or e.counted
            attempts += counted
            gives_up = isinstance(e, _Permanent) or (counted and attempts >= MAX_ATTEMPTS)
            conn.execute(
                "UPDATE documents SET attempts = %s, last_error = %s, status = %s, "
                "next_attempt_at = now() + %s WHERE id = %s",
                (
                    attempts,
                    str(e),
                    "failed" if gives_up else "queued",
                    BACKOFF * 2 ** (attempts - 1) if counted else BACKOFF,
                    doc_id,
                ),
            )
            conn.commit()
            failures[doc_id] = str(e)
            streak = streak + 1 if isinstance(e, _Transient) and e.outage else 0
            if streak >= OUTAGE_STOP:
                failures[doc_id] += (
                    f"; {streak} connection errors or 5xx answers in a row, "
                    "the run stopped and the rest stays queued"
                )
                break
            continue
        streak = 0
        sha256 = hashlib.sha256(response.content).hexdigest()
        path = _store(response.content, sha256, url)
        conn.execute(
            "UPDATE documents SET status = 'downloaded', sha256 = %s, storage_path = %s, "
            "content_type = %s, fetched_at = now(), last_error = NULL WHERE id = %s",
            (sha256, path, response.headers.get("content-type"), doc_id),
        )
        conn.commit()
        downloaded += 1
    return downloaded, failures


def _fetch(client, url: str) -> httpx.Response:
    """The response, or _Blocked, _Permanent or _Transient with a message safe to store."""
    try:
        response = client.get(url)
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if status in BLOCKING_STATUSES:
            raise _Blocked(f"blocked by SEC: HTTP {status}", _retry_after(e.response)) from None
        if status in PERMANENT_STATUSES:
            raise _Permanent(f"HTTP {status}") from None
        raise _Transient(f"HTTP {status}", outage=status >= 500) from None
    except ResponseTooBig as e:
        raise _Permanent(f"file is {e}") from None
    except httpx.TransportError as e:
        raise _Transient(f"{type(e).__name__}: {e}"[:200], outage=True, counted=False) from None
    body = response.content
    if not body:
        raise _Transient("empty body")
    if is_block_page(body):
        raise _Blocked("blocked by SEC: block page")
    return response


def _retry_after(response: httpx.Response) -> timedelta:
    value = response.headers.get("retry-after", "")
    try:
        return timedelta(seconds=int(value))
    except ValueError:
        try:
            return max(parsedate_to_datetime(value) - datetime.now(UTC), timedelta(0))
        except (TypeError, ValueError):
            return timedelta(0)


def _store(data: bytes, sha256: str, url: str) -> str:
    """Write the bytes under raw_dir/<2 hex>/<sha256><ext> unless already there. Returns the
    path relative to raw_dir."""
    raw_dir = settings.raw_dir
    folder = raw_dir / sha256[:2]
    folder.mkdir(parents=True, exist_ok=True)
    for existing in folder.glob(f"{sha256}*"):  # any extension: identical bytes share one file
        if hashlib.sha256(existing.read_bytes()).hexdigest() == sha256:
            return existing.relative_to(raw_dir).as_posix()
    ext = Path(urlsplit(url).path).suffix.lower()
    final = folder / (sha256 + (ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else ""))
    _write(final, data)
    return final.relative_to(raw_dir).as_posix()


def _write(final: Path, data: bytes) -> None:
    """Write through a temporary file in the same folder, flushed to disk before the rename."""
    fd, tmp = tempfile.mkstemp(dir=final.parent, prefix=".part-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _intact(file: Path, sha256: str) -> bool:
    return file.is_file() and hashlib.sha256(file.read_bytes()).hexdigest() == sha256


def retry_failed(conn: psycopg.Connection) -> int:
    """Queue the documents whose download failed again. Returns how many. Documents that were
    downloaded and then failed in `process` (they have a sha256) are not touched."""
    count = conn.execute(
        "UPDATE documents SET status = 'queued', attempts = 0, next_attempt_at = now(), "
        "last_error = NULL WHERE source = 'edgar' AND status = 'failed' AND sha256 IS NULL"
    ).rowcount
    conn.commit()
    return count


def repair(conn: psycopg.Connection, client) -> tuple[int, int, dict[int, str]]:
    """Check every stored original against its sha256 and fetch missing or damaged ones again.
    Returns (originals checked, restored, {document id: problem}).

    New bytes that match the stored hash restore the file only. Different bytes are reported
    and nothing is replaced. A document that failed in `process` becomes 'downloaded' again
    once its original is back. Raises ValueError if most originals are missing (wrong RAW_DIR?).
    Stops like `download_pending` when SEC blocks us or is unreachable.
    """
    raw_dir = settings.raw_dir
    if not raw_dir.is_dir():
        raise ValueError(f"RAW_DIR {raw_dir} is not a folder")
    rows = conn.execute(
        "SELECT id, url, sha256, storage_path FROM documents "
        "WHERE source = 'edgar' AND sha256 IS NOT NULL AND storage_path IS NOT NULL ORDER BY id"
    ).fetchall()
    state: dict[str, str] = {}  # path -> 'ok', 'missing' or 'damaged'; shared files read once
    broken = []
    for doc_id, url, sha256, path in rows:
        file = raw_dir / path
        if path not in state:
            if not file.is_file():
                state[path] = "missing"
            else:
                state[path] = "ok" if _intact(file, sha256) else "damaged"
        if state[path] != "ok":
            broken.append((doc_id, url, sha256, path))
    missing = sum(1 for s in state.values() if s == "missing")
    if state and missing / len(state) > REPAIR_MISSING_LIMIT:
        raise ValueError(
            f"{missing} of {len(state)} originals are missing from {raw_dir}: is RAW_DIR right? "
            "Nothing was downloaded."
        )
    restored, failures, streak = 0, {}, 0
    for doc_id, url, sha256, path in broken:
        if _intact(raw_dir / path, sha256):
            continue  # restored by an earlier row that shares this file
        try:
            response = _fetch(client, url)
        except _Blocked as e:
            failures[doc_id] = str(e)
            break
        except (_Permanent, _Transient) as e:
            failures[doc_id] = str(e)
            streak = streak + 1 if isinstance(e, _Transient) and e.outage else 0
            if streak >= OUTAGE_STOP:
                failures[doc_id] += f"; {streak} errors in a row, the run stopped"
                break
            continue
        streak = 0
        new = hashlib.sha256(response.content).hexdigest()
        if new != sha256:
            failures[doc_id] = (
                f"SEC now serves different bytes (sha256 {new}, stored {sha256}); "
                "the original was not replaced"
            )
            continue
        (raw_dir / path).parent.mkdir(parents=True, exist_ok=True)
        _write(raw_dir / path, response.content)
        conn.execute(
            "UPDATE documents SET status = 'downloaded', last_error = NULL "
            "WHERE sha256 = %s AND storage_path = %s AND status = 'failed'",
            (sha256, path),
        )
        conn.commit()
        restored += 1
    return len(state), restored, failures

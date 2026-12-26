import fcntl
import math
import time
from urllib.parse import urlsplit

import httpx

from ledgerlens.config import settings

BLOCKING_STATUSES = (403, 429)
# SEC answers 200 with a small HTML page when it throttles or blocks automated clients.
BLOCK_PAGE_MARKERS = (b"undeclared automated tool", b"request rate threshold exceeded")
BLOCK_PAGE_MAX_BYTES = 20_000


def is_block_page(body: bytes) -> bool:
    return len(body) < BLOCK_PAGE_MAX_BYTES and any(m in body.lower() for m in BLOCK_PAGE_MARKERS)


def _last_slot(content: str, now: float) -> float:
    """The latest slot already given out, from the rate file ("slot written_at"), or 0 when the
    file is empty or garbled (a crash in the middle of a write). A slot is trusted however far
    ahead it is, since a long queue of waiting requests really does reserve that far; but a
    file written in the future (the clock was set back since) is a leftover, not a queue."""
    try:
        slot, written_at = (float(x) for x in content.split())
    except ValueError:
        return 0.0
    if not (math.isfinite(slot) and math.isfinite(written_at)) or written_at > now + 1:
        return 0.0
    return slot


class ResponseTooBig(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"over the size limit of {limit // 1_000_000} MB")
        self.limit = limit


class EdgarClient:
    """HTTPS client for sec.gov hosts. Spaces requests evenly across threads and across
    processes on this machine (the next free time is kept in a file under flock, so a crashed
    process leaves nothing behind).

    SEC allows 10 requests per second; the default stays below that. No retries here. An
    answer is read as a stream: more than `max_bytes` decoded bytes raises ResponseTooBig, and
    more than `max_seconds` in total raises httpx.ReadTimeout.
    """

    def __init__(
        self,
        max_per_second: float = 8,
        transport: httpx.BaseTransport | None = None,
        max_bytes: int = 100_000_000,
        max_seconds: float = 300,
    ) -> None:
        self._http = httpx.Client(
            headers={"User-Agent": settings.sec_user_agent}, timeout=30, transport=transport
        )
        self._interval = 1 / max_per_second
        self._rate_file = settings.raw_dir.parent / "edgar-rate-limit"
        self._max_bytes = max_bytes
        self._max_seconds = max_seconds

    def _reserve_slot(self) -> float:
        """Take the next free time (seconds since the epoch) and return it. Slots are at least
        one interval apart, however many requests are already waiting for theirs."""
        self._rate_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self._rate_file, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # held while the next free time is taken
            f.seek(0)
            now = time.time()
            last = _last_slot(f.read(), now)
            slot = max(now, last + self._interval)
            f.seek(0)
            f.truncate()
            f.write(f"{slot!r} {now!r}")
        return slot

    def _wait_for_slot(self) -> None:
        delay = self._reserve_slot() - time.time()
        if delay > 0:
            time.sleep(delay)

    def get(self, url: str) -> httpx.Response:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme != "https":
            raise ValueError(f"EdgarClient only uses https, not {parts.scheme!r}")
        if not (host == "sec.gov" or host.endswith(".sec.gov")):
            raise ValueError(f"EdgarClient only talks to sec.gov hosts, not {host!r}")
        self._wait_for_slot()
        deadline = time.monotonic() + self._max_seconds
        with self._http.stream("GET", url) as response:
            response.raise_for_status()
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > self._max_bytes:
                    raise ResponseTooBig(self._max_bytes)
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout(f"more than {self._max_seconds:g} s for one answer")
                chunks.append(chunk)
            headers = [
                (k, v)
                for k, v in response.headers.multi_items()
                if k.lower() not in ("content-encoding", "content-length")
            ]
            return httpx.Response(
                response.status_code,
                headers=headers,
                content=b"".join(chunks),
                request=response.request,
            )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "EdgarClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

import httpx
import lxml.etree
import lxml.html

from ledgerlens.edgar.client import BLOCKING_STATUSES, is_block_page
from ledgerlens.models import DocumentRef

DEFAULT_DOC_TYPES = [
    "10-K",
    "10-K/A",
    "10-KT",
    "10-KT/A",
    "10-Q",
    "10-Q/A",
    "8-K",
    "8-K/A",
    "DEF 14A",
    "4",
    "4/A",
    "S-1",
    "424B4",
]
# Exhibits collected with a filing. EX-13 is the annual report to shareholders, where some
# companies (IBM) put the financial statements their 10-K only refers to.
EXHIBITS = {
    "8-K": "EX-99",
    "8-K/A": "EX-99",
    "10-K": "EX-13",
    "10-K/A": "EX-13",
    "10-KT": "EX-13",
    "10-KT/A": "EX-13",
}
# Forms of foreign companies. Not collected; a company that files them is warned about.
UNSUPPORTED_FORMS = ("20-F", "40-F", "6-K")
SUBMISSIONS = "https://data.sec.gov/submissions/"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data/"


class Getter(Protocol):
    def get(self, url: str) -> httpx.Response: ...


@dataclass
class Found:
    documents: list[DocumentRef] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # accession -> why it was not queued
    unsupported: Counter[str] = field(default_factory=Counter)  # form -> filings skipped


class Blocked(Exception):
    """SEC blocks us: 403, 429 or a block page. `found` holds what was found before that."""

    def __init__(self, reason: str, found: Found | None = None) -> None:
        super().__init__(f"blocked by SEC: {reason}")
        self.found = found or Found()


class IndexPageError(Exception):
    """The answer is not a filing index page."""


def get(client: Getter, url: str) -> httpx.Response:
    """client.get, but raises Blocked if SEC blocks us. Other HTTP errors are raised as they are."""
    try:
        response = client.get(url)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in BLOCKING_STATUSES:
            raise Blocked(f"HTTP {e.response.status_code}") from None
        raise
    if is_block_page(response.content):
        raise Blocked("block page")
    return response


def get_json(client: Getter, url: str):
    response = get(client, url)
    try:
        return response.json()
    except ValueError:
        raise ValueError(f"SEC did not answer with JSON for {url}") from None


def describe(e: Exception) -> str:
    """One line about a failed request. Never the request itself, so no headers."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    if isinstance(e, Blocked | IndexPageError):
        return str(e)
    return f"{type(e).__name__}: {e}"[:200]


def unsupported_warning(counts: Counter[str]) -> str | None:
    if not counts:
        return None
    skipped = ", ".join(f"{n} {form}" for form, n in sorted(counts.items()))
    return f"{sum(counts.values())} filings skipped ({skipped}): these forms are not collected"


def unsupported_forms(client: Getter, cik: str, cutoff: date) -> Counter[str]:
    """Count of the unsupported forms filed since `cutoff` among the company's recent filings
    (one request)."""
    recent = get_json(client, f"{SUBMISSIONS}CIK{int(cik):010d}.json")["filings"]["recent"]
    return Counter(
        form
        for form, filed in zip(recent["form"], recent["filingDate"], strict=True)
        if form in UNSUPPORTED_FORMS and filed >= cutoff.isoformat()
    )


def _filings(client: Getter, cik: str, cutoff: date) -> list[dict]:
    """Filings from `recent` plus every older page that reaches back to the cutoff."""
    data = get_json(client, f"{SUBMISSIONS}CIK{cik}.json")["filings"]
    columns = [data["recent"]]
    for page in data["files"]:
        if page["filingTo"] >= cutoff.isoformat():
            columns.append(get_json(client, SUBMISSIONS + page["name"]))
    return [
        dict(zip(c, row, strict=True)) for c in columns for row in zip(*c.values(), strict=True)
    ]


def _exhibits(
    client: Getter, cik: int, accession: str, wanted: str
) -> list[tuple[str, str, str | None]]:
    """(filename, type, description) of the exhibits of type `wanted` (EX-99 is also EX-99.1),
    from the filing's index page."""
    url = f"{ARCHIVES}{cik}/{accession.replace('-', '')}/{accession}-index.htm"
    try:
        page = lxml.html.fromstring(get(client, url).content)
    except lxml.etree.ParserError:
        raise IndexPageError("the answer is empty") from None
    if not page.xpath('//table[@class="tableFile"]'):
        raise IndexPageError("the answer has no Document Format Files table")
    found = []
    for row in page.xpath('(//table[@class="tableFile"])[1]//tr[td]'):
        cells = row.xpath("td")
        doc_type = cells[3].text_content().strip()
        links = cells[2].xpath(".//a/@href")
        if doc_type.partition(".")[0] == wanted and links:
            found.append((links[0].rsplit("/", 1)[-1], doc_type, cells[1].text_content().strip()))
    return found


def find_documents(
    client: Getter,
    entity_id: int,
    cik: str,
    cutoff: date,
    doc_types: Collection[str] = DEFAULT_DOC_TYPES,
    known_filings: Collection[str] = (),
) -> Found:
    """Files of the company's filings since `cutoff`, one DocumentRef each. Reads only EDGAR.

    Filings in `known_filings` (accession numbers) are skipped, so their index pages are not read.
    An 8-K or 10-K whose index page cannot be read (HTTP error, or an answer that is not an
    index page) is left out entirely and listed in `failed`; the other filings are still found.
    Raises
    Blocked if SEC blocks us (403, 429, block page), with what was found so far. Other request
    errors are raised.
    """
    cik = f"{int(cik):010d}"
    found = Found()
    try:
        for f in _filings(client, cik, cutoff):
            accession = f["accessionNumber"]
            if (
                f["form"] in UNSUPPORTED_FORMS
                and f["form"] not in doc_types
                and f["filingDate"] >= cutoff.isoformat()
            ):
                found.unsupported[f["form"]] += 1
            if (
                f["form"] not in doc_types
                or f["filingDate"] < cutoff.isoformat()
                or accession in known_filings
                or not f["primaryDocument"]
            ):
                continue

            # Zone-suffixed values are real UTC (checked against the index pages' Eastern times);
            # pre-2001 filings carry a made-up midnight-Eastern time.
            published_at = datetime.fromisoformat(f["acceptanceDateTime"])
            period_end = date.fromisoformat(f["reportDate"]) if f["reportDate"] else None
            # Form 4 lists the rendered path xslF345X05/file.xml; the raw XML sits one level up.
            main_file = f["primaryDocument"]
            if main_file.startswith("xsl"):
                main_file = main_file.rsplit("/", 1)[-1]
            files = [(main_file, f["form"], f["primaryDocDescription"] or None)]
            if wanted := EXHIBITS.get(f["form"]):
                try:
                    files += _exhibits(client, int(cik), accession, wanted)
                except (httpx.HTTPStatusError, IndexPageError) as e:
                    found.failed[accession] = f"index page: {describe(e)}"
                    continue

            for filename, doc_type, title in files:
                found.documents.append(
                    DocumentRef(
                        entity_id=entity_id,
                        source="edgar",
                        source_doc_id=f"{accession}/{filename}",
                        filing_ref=accession,
                        doc_type=doc_type,
                        title=title,
                        url=f"{ARCHIVES}{int(cik)}/{accession.replace('-', '')}/{filename}",
                        published_at=published_at,
                        period_end=period_end,
                    )
                )
    except Blocked as e:
        e.found = found
        raise
    return found

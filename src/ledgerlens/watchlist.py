from datetime import date

import psycopg

from ledgerlens.edgar.client import EdgarClient
from ledgerlens.edgar.finder import (
    DEFAULT_DOC_TYPES,
    Blocked,
    describe,
    find_documents,
    get_json,
    unsupported_forms,
    unsupported_warning,
)

MAX_ACTIVE = 25
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"


class WatchlistFull(ValueError):
    """The watchlist has MAX_ACTIVE active entries."""


def add_company(
    conn: psycopg.Connection, client: EdgarClient, ticker: str, years: int | None = None
) -> tuple[int, str, str | None]:
    """Watch a US company by ticker, or reactivate it.

    Returns (entity_id, name, warning), the warning being about filings that will not be
    collected (or None). SEC's ticker list decides who holds the ticker: if another entity held
    it, it moves to this company. Makes one more request, for the company's filings.
    """
    ticker = ticker.upper()
    found = [c for c in get_json(client, TICKERS_URL).values() if c["ticker"] == ticker]
    if not found:
        raise ValueError(f"No SEC company has ticker {ticker}")
    cik, name = f"{found[0]['cik_str']:010d}", found[0]["title"]

    row = conn.execute(
        "SELECT entity_id FROM entity_identifiers WHERE scheme = 'cik' AND value = %s", (cik,)
    ).fetchone()
    if row:
        entity_id = row[0]
    else:
        entity_id = conn.execute(
            "INSERT INTO entities (kind, name, country) VALUES ('company', %s, 'US') RETURNING id",
            (name,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO entity_identifiers (entity_id, scheme, value) VALUES (%s, 'cik', %s)",
            (entity_id, cik),
        )
    conn.execute(
        "DELETE FROM entity_identifiers WHERE scheme = 'ticker' AND value = %s AND entity_id <> %s",
        (ticker, entity_id),
    )
    conn.execute(
        "INSERT INTO entity_identifiers (entity_id, scheme, value) VALUES (%s, 'ticker', %s) "
        "ON CONFLICT DO NOTHING",
        (entity_id, ticker),
    )

    row = conn.execute("SELECT active FROM watchlist WHERE entity_id = %s", (entity_id,)).fetchone()
    if not (row and row[0]):
        (active,) = conn.execute("SELECT count(*) FROM watchlist WHERE active").fetchone()
        if active >= MAX_ACTIVE:
            raise WatchlistFull(
                f"The watchlist already has {MAX_ACTIVE} active entries. "
                "Remove one with `watch remove TICKER` first."
            )
    conn.execute(
        "INSERT INTO watchlist (entity_id) VALUES (%s) "
        "ON CONFLICT (entity_id) DO UPDATE SET active = true",
        (entity_id,),
    )
    if years is not None:
        conn.execute(
            "UPDATE watchlist SET backfill_years = %s WHERE entity_id = %s", (years, entity_id)
        )
    (years,) = conn.execute(
        "SELECT backfill_years FROM watchlist WHERE entity_id = %s", (entity_id,)
    ).fetchone()
    return entity_id, name, unsupported_warning(unsupported_forms(client, cik, _cutoff(years)))


def list_watched(conn: psycopg.Connection) -> list[tuple[str | None, str, int, bool]]:
    """(ticker, name, backfill_years, active) for every entry, active ones first."""
    return conn.execute(
        "SELECT (SELECT min(value) FROM entity_identifiers i "
        "        WHERE i.entity_id = e.id AND i.scheme = 'ticker'), "
        "       e.name, w.backfill_years, w.active "
        "FROM watchlist w JOIN entities e ON e.id = w.entity_id "
        "ORDER BY w.active DESC, e.name"
    ).fetchall()


def remove_company(conn: psycopg.Connection, ticker: str) -> str:
    """Deactivate a watched company. Its documents stay. Returns its name."""
    row = conn.execute(
        "UPDATE watchlist w SET active = false FROM entity_identifiers i, entities e "
        "WHERE i.scheme = 'ticker' AND i.value = %s AND i.entity_id = w.entity_id "
        "AND e.id = w.entity_id RETURNING e.name",
        (ticker.upper(),),
    ).fetchone()
    if not row:
        raise ValueError(f"{ticker.upper()} is not on the watchlist")
    return row[0]


def delete_company(conn: psycopg.Connection, entity_id: int) -> tuple[str, list[str]]:
    """Delete a company and everything stored for it. The caller commits.

    Returns (name, originals): the storage paths no other company uses, for the caller to
    delete after the commit. Raises ValueError if there is no such company.
    """
    row = conn.execute("SELECT name FROM entities WHERE id = %s", (entity_id,)).fetchone()
    if not row:
        raise ValueError("That company is not in the database")
    originals = [
        path
        for (path,) in conn.execute(
            "SELECT DISTINCT storage_path FROM documents d "
            "WHERE entity_id = %(id)s AND storage_path IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM documents o "
            "WHERE o.storage_path = d.storage_path AND o.entity_id <> %(id)s)",
            {"id": entity_id},
        )
    ]
    # Blocks, figures, insider trades, passages and quarantine go with the documents;
    # identifiers and the watchlist entry go with the entity.
    conn.execute("DELETE FROM documents WHERE entity_id = %s", (entity_id,))
    conn.execute("DELETE FROM entities WHERE id = %s", (entity_id,))
    return row[0], originals


def _cutoff(years: int) -> date:
    today = date.today()
    try:
        return today.replace(year=today.year - years)
    except ValueError:  # 29 February
        return today.replace(year=today.year - years, day=28)


def discover(
    conn: psycopg.Connection, client: EdgarClient
) -> tuple[int, dict[str, str], list[str]]:
    """Queue new documents of every active US company.

    Returns (number of new documents, {what failed: error}, warnings). A company that failed
    is skipped, the others go on. A filing whose index page cannot be read fails alone: it is
    queued in no part and tried again next run, the company's other filings are queued. If SEC
    blocks us (403, 429) the run stops there, keeping what was found. Each company's documents
    are inserted together and committed before the next company.
    """
    entries = conn.execute(
        "SELECT e.id, e.name, i.value, w.backfill_years, w.doc_types "
        "FROM watchlist w JOIN entities e ON e.id = w.entity_id "
        "JOIN entity_identifiers i ON i.entity_id = e.id AND i.scheme = 'cik' "
        "WHERE w.active AND e.country = 'US' ORDER BY e.id"
    ).fetchall()
    new, failures, warnings = 0, {}, []
    for entity_id, name, cik, years, doc_types in entries:
        blocked = None
        try:
            known = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT filing_ref FROM documents WHERE entity_id = %s", (entity_id,)
                )
            ]
            try:
                found = find_documents(
                    client, entity_id, cik, _cutoff(years), doc_types or DEFAULT_DOC_TYPES, known
                )
            except Blocked as e:
                found, blocked = e.found, e
            inserted = 0
            with conn.transaction():
                for d in found.documents:
                    inserted += conn.execute(
                        "INSERT INTO documents (entity_id, source, source_doc_id, filing_ref, "
                        "doc_type, title, url, published_at, period_end) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (entity_id, source, source_doc_id) DO NOTHING",
                        (
                            d.entity_id,
                            d.source,
                            d.source_doc_id,
                            d.filing_ref,
                            d.doc_type,
                            d.title,
                            d.url,
                            d.published_at,
                            d.period_end,
                        ),
                    ).rowcount
            conn.commit()  # what was found is kept even if the run is stopped later
            new += inserted
            for accession, error in found.failed.items():
                failures[f"{name} filing {accession}"] = error
            if warning := unsupported_warning(found.unsupported):
                warnings.append(f"{name}: {warning}")
        except Exception as e:  # one company failing must not stop the others
            failures[name] = describe(e)
        if blocked:
            failures[name] = f"{blocked}; run stopped, the remaining companies were not checked"
            break
    return new, failures, warnings

import argparse
import sys

import httpx
import psycopg

from ledgerlens import access, watchlist
from ledgerlens.config import settings
from ledgerlens.db import connect, migrate
from ledgerlens.downloader import download_pending, repair, retry_failed
from ledgerlens.edgar.client import EdgarClient
from ledgerlens.edgar.finder import Blocked, describe
from ledgerlens.embedding import get_embedder
from ledgerlens.passages import index_pending
from ledgerlens.processor import process_pending
from ledgerlens.reader_role import ReaderError, setup_reader
from ledgerlens.search import search


def _format_hit(rank: int, hit) -> str:
    period = f", period ended {hit.period_end}" if hit.period_end else ""
    where = f"{hit.url}#{hit.anchor[1:]}" if hit.anchor.startswith("#") else hit.url
    lines = [
        f"{rank}. {hit.entity_name}, {hit.doc_type}, published {hit.published_at:%Y-%m-%d}"
        f"{period}  (score {hit.score:.4f})",
        f"   {hit.section or '-'}",
        f"   {where}" + ("" if hit.anchor.startswith("#") else f"  at {hit.anchor}"),
        f"   {hit.text[:500]}" + ("..." if len(hit.text) > 500 else ""),
    ]
    if hit.other_document_ids:
        others = ", ".join(map(str, hit.other_document_ids))
        lines.append(f"   same text also in documents {others}")
    return "\n".join(lines)


class _NoUserAgent(Exception):
    pass


def _client() -> EdgarClient:
    try:
        return EdgarClient()
    except RuntimeError as e:  # SEC_USER_AGENT is not set
        raise _NoUserAgent(str(e)) from None


def _access(args) -> int:
    if args.command == "setup-access":
        with connect() as conn:
            access.setup(conn)
        print("the database of keys is ready")
        return 0
    try:
        conn = psycopg.connect(access.owner_conninfo())
    except psycopg.OperationalError:
        raise access.AccessError("no database of keys: run `setup-access` first") from None
    with conn:
        if args.action == "create":
            key = access.create_key(conn, args.name)
            conn.commit()
            print(f"Key of {args.name.strip()}, shown only now:\n{key}")
        elif args.action == "revoke":
            access.revoke_key(conn, args.name)
            print(f"the key of {args.name.strip()} no longer works")
        else:
            for name, created, revoked, calls, last in access.list_keys(conn):
                state = f"revoked {revoked:%Y-%m-%d}" if revoked else "active"
                used = f"{last:%Y-%m-%d %H:%M}" if last else "never"
                print(f"{name}: {state}, created {created:%Y-%m-%d}, {calls} calls in the last "
                      f"24 hours, last used {used}")  # fmt: skip
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except _NoUserAgent as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _main(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="ledgerlens")
    commands = parser.add_subparsers(dest="command", required=True)

    watch = commands.add_parser("watch", help="manage the watchlist")
    actions = watch.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="watch a US company")
    add.add_argument("ticker")
    add.add_argument("--years", type=int, help="years of past documents to load (default 5)")
    actions.add_parser("list", help="show the watchlist")
    remove = actions.add_parser("remove", help="stop watching a company; its documents stay")
    remove.add_argument("ticker")

    commands.add_parser("discover", help="find new documents of watched companies and queue them")

    download = commands.add_parser("download", help="fetch queued documents, keep the originals")
    download.add_argument("--limit", type=int, help="try at most this many documents")
    mode = download.add_mutually_exclusive_group()
    mode.add_argument(
        "--retry-failed", action="store_true", help="queue failed downloads again first"
    )
    mode.add_argument(
        "--repair",
        action="store_true",
        help="check the stored originals against their sha256 and fetch damaged or missing ones",
    )

    process = commands.add_parser("process", help="read downloaded documents into the database")
    process.add_argument("--limit", type=int, help="try at most this many documents")
    process.add_argument(
        "--redo", action="store_true", help="also re-read parsed and unreadable documents"
    )

    index = commands.add_parser("index", help="create searchable passages for parsed documents")
    index.add_argument("--limit", type=int, help="index at most this many documents")

    find = commands.add_parser("search", help="search passages by meaning and keywords")
    find.add_argument("query")
    find.add_argument("--company", metavar="TICKER", help="only this watched company")
    find.add_argument("--limit", type=int, default=10)

    commands.add_parser(
        "setup-reader",
        help="create the read-only database role the MCP server uses (password from "
        "LEDGERLENS_READER_PASSWORD) and give it SELECT; safe to repeat",
    )
    commands.add_parser("mcp", help="run the read-only MCP server on stdio")
    commands.add_parser(
        "setup-access",
        help="create the database of keys and usage, and the login that checks them (password "
        "from LEDGERLENS_GATE_PASSWORD); safe to repeat",
    )
    keys = commands.add_parser("keys", help="the keys of people who connect over HTTP")
    key_actions = keys.add_subparsers(dest="action", required=True)
    key_actions.add_parser("list", help="names, dates and calls; never the keys")
    for action, text in (("create", "make a key; it is shown once"), ("revoke", "stop a key")):
        key_actions.add_parser(action, help=text).add_argument("name")
    commands.add_parser("setup", help="migrate, setup-reader and setup-access, for the server")
    http = commands.add_parser("serve", help="run the MCP server over HTTP")
    http.add_argument("--host", default="127.0.0.1", help="default: this machine only")
    http.add_argument("--port", type=int, default=8000)
    commands.add_parser("web", help="run the local page to add companies (127.0.0.1:8082)")

    args = parser.parse_args(argv)
    if args.command in ("mcp", "serve"):  # never connects as the owner
        try:
            if args.command == "mcp":
                from ledgerlens.mcp_server import serve

                serve()
            else:
                from ledgerlens.http_server import serve as serve_http

                serve_http(args.host, args.port)
        except (ReaderError, access.AccessError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        return 0
    if args.command == "setup":
        migrate()
        return _main(["setup-reader"]) or _main(["setup-access"])
    if args.command in ("setup-access", "keys"):
        try:
            return _access(args)
        except access.AccessError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    if args.command == "web":
        from ledgerlens.web import serve as serve_web

        serve_web()
        return 0
    with connect() as conn:
        if args.command == "setup-reader":
            try:
                setup_reader(conn, settings.reader_role, settings.reader_password or "")
            except ReaderError as e:
                conn.rollback()
                print(f"error: {e}", file=sys.stderr)
                return 2
            print(f"role {settings.reader_role} can read, and only read, this database")
            return 0
        if args.command == "download":
            with _client() as client:
                if args.repair:
                    try:
                        checked, restored, failures = repair(conn, client)
                    except ValueError as e:
                        print(f"error: {e}", file=sys.stderr)
                        return 2
                    print(f"checked {checked} originals, restored {restored}")
                else:
                    if args.retry_failed:
                        print(f"queued {retry_failed(conn)} failed downloads again")
                    count, failures = download_pending(conn, client, args.limit)
                    print(f"downloaded {count} documents")
            for doc_id, error in failures.items():
                print(f"FAILED document {doc_id}: {error}", file=sys.stderr)
            return 1 if failures else 0
        if args.command == "process":
            counts, failures = process_pending(conn, args.limit, args.redo)
            print(", ".join(f"{n} {name}" for name, n in counts.items()))
            for doc_id, error in failures.items():
                print(f"FAILED document {doc_id}: {error}", file=sys.stderr)
            return 1 if failures else 0
        if args.command == "index":
            counts = index_pending(conn, get_embedder(), args.limit)
            print(", ".join(f"{n} {name}" for name, n in counts.items()))
            return 0
        if args.command == "search":
            entity_id = None
            if args.company:
                row = conn.execute(
                    "SELECT entity_id FROM entity_identifiers WHERE scheme = 'ticker' "
                    "AND value = %s",
                    (args.company.upper(),),
                ).fetchone()
                if row is None:
                    print(f"error: {args.company.upper()} is not a known ticker", file=sys.stderr)
                    return 2
                entity_id = row[0]
            hits = search(conn, args.query, entity_id=entity_id, limit=args.limit)
            for i, hit in enumerate(hits, 1):
                print(_format_hit(i, hit))
            return 0
        if args.command == "discover":
            with _client() as client:
                new, failures, warnings = watchlist.discover(conn, client)
            conn.commit()
            print(f"queued {new} new documents")
            for warning in warnings:
                print(f"WARNING {warning}", file=sys.stderr)
            for name, error in failures.items():
                print(f"FAILED {name}: {error}", file=sys.stderr)
            return 1 if failures else 0
        try:
            if args.action == "add":
                with _client() as client:
                    _, name, warning = watchlist.add_company(conn, client, args.ticker, args.years)
                print(f"watching {name}")
                if warning:
                    print(f"WARNING {warning}", file=sys.stderr)
            elif args.action == "remove":
                print(f"stopped watching {watchlist.remove_company(conn, args.ticker)}")
            else:
                for ticker, name, years, active in watchlist.list_watched(conn):
                    status = "" if active else "  (inactive)"
                    print(f"{ticker or '-':8} {name}  {years}y{status}")
        except ValueError as e:
            conn.rollback()
            print(f"error: {e}", file=sys.stderr)
            return 2
        except (httpx.HTTPError, Blocked) as e:
            conn.rollback()
            print(f"error: SEC request failed, {describe(e)}", file=sys.stderr)
            return 1
        conn.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())

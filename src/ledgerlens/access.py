"""Who may use the server over HTTP and how much: one key per person, limits, and a record of use.

They live in their own database, next to the one of the filings (`<its name>_access`), and the
server reaches them with its own login, the gate, which has no right on any filing. A key is shown
once; only its SHA-256 is kept."""

import hashlib
import secrets
from dataclasses import dataclass

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from ledgerlens.config import settings
from ledgerlens.reader_role import ROLE_NAME

PREFIX = "ll_"
LIMITS = ((60, 60, "a minute"), (2_000, 86_400, "a day"))  # calls, seconds, in words
SCHEMA = """
CREATE TABLE IF NOT EXISTS keys (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    sha256 text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
-- A person whose key was revoked can get a new one under the same name.
CREATE UNIQUE INDEX IF NOT EXISTS keys_one_active_per_name ON keys (name) WHERE revoked_at IS NULL;
-- One row per tool call that was let through. Never the key or what was asked.
CREATE TABLE IF NOT EXISTS usage (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key_id bigint NOT NULL REFERENCES keys (id),
    tool text NOT NULL,
    at timestamptz NOT NULL,
    ms integer,    -- NULL: the call did not finish
    chars integer  -- length of the answer
);
CREATE INDEX IF NOT EXISTS usage_key_id_at_idx ON usage (key_id, at);
"""


class AccessError(Exception):
    """A problem the owner can solve. The message is safe to show to the owner."""


@dataclass(frozen=True)
class Refused:
    message: str  # for the AI of the user


def _name() -> str:
    return conninfo_to_dict(settings.database_url)["dbname"] + "_access"


def owner_conninfo() -> str:
    return make_conninfo(settings.database_url, dbname=_name())


def gate_conninfo() -> str:
    """The gate's own name and password: the owner's are never carried over."""
    if not settings.gate_password:
        raise AccessError("LEDGERLENS_GATE_PASSWORD is not set: see `setup-access` in the README.")
    base = conninfo_to_dict(settings.database_url)
    keep = {k: v for k, v in base.items() if k in ("host", "hostaddr", "port", "sslmode")}
    return make_conninfo(
        "", user=settings.gate_role, password=settings.gate_password, dbname=_name(), **keep
    )


def setup(conn: psycopg.Connection) -> None:
    """Create the database, its tables and the gate's login. Safe to repeat: it keeps the keys and
    resets the gate's password and rights. `conn` is the owner's, to the filings."""
    role, password = settings.gate_role, settings.gate_password
    if not password:
        raise AccessError("LEDGERLENS_GATE_PASSWORD is not set")
    (owner,) = conn.execute("SELECT current_user").fetchone()
    if not ROLE_NAME.fullmatch(role) or role in (owner, settings.reader_role):
        raise AccessError("LEDGERLENS_GATE_ROLE must be a login of its own")
    conn.commit()
    conn.autocommit = True  # CREATE DATABASE cannot run in a transaction
    gate, database = sql.Identifier(role), sql.Identifier(_name())
    if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (_name(),)).fetchone():
        conn.execute(sql.SQL("CREATE DATABASE {}").format(database))
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    conn.execute(
        sql.SQL(
            "{} ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS "
            "PASSWORD {}"
        ).format(sql.SQL("ALTER" if exists else "CREATE"), gate, sql.Literal(password))
    )
    with psycopg.connect(owner_conninfo()) as access:
        access.execute(SCHEMA)
        for statement in (
            "REVOKE ALL ON DATABASE {database} FROM PUBLIC",
            "GRANT CONNECT ON DATABASE {database} TO {gate}",
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {gate}",
            "GRANT SELECT ON keys TO {gate}",
            "GRANT SELECT, INSERT, UPDATE (ms, chars) ON usage TO {gate}",
        ):
            access.execute(sql.SQL(statement).format(gate=gate, database=database))


# --- the owner's commands -------------------------------------------------------------------


def create_key(conn: psycopg.Connection, name: str) -> str:
    """A new key for a person. It cannot be shown again."""
    name = name.strip()
    if not name or len(name) > 60 or not name.isprintable():
        raise AccessError("the name must have 1 to 60 printable characters")
    key = PREFIX + secrets.token_urlsafe(32)
    try:
        conn.execute("INSERT INTO keys (name, sha256) VALUES (%s, %s)", (name, _hash(key)))
    except psycopg.errors.UniqueViolation:
        raise AccessError(f"{name} already has a key: revoke it first") from None
    return key


def revoke_key(conn: psycopg.Connection, name: str) -> None:
    done = conn.execute(
        "UPDATE keys SET revoked_at = now() WHERE name = %s AND revoked_at IS NULL", (name.strip(),)
    )
    if not done.rowcount:
        raise AccessError(f"{name} has no active key")


def list_keys(conn: psycopg.Connection) -> list[tuple]:
    """(name, created, revoked or None, calls in the last 24 hours, last call or None)"""
    return conn.execute(
        "SELECT k.name, k.created_at, k.revoked_at, "
        "count(u.id) FILTER (WHERE u.at > now() - interval '1 day'), max(u.at) "
        "FROM keys k LEFT JOIN usage u ON u.key_id = k.id GROUP BY k.id ORDER BY k.id"
    ).fetchall()


# --- the server, as the gate ------------------------------------------------------------------


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def find_key(conn: psycopg.Connection, key: str) -> int | None:
    """The id of an active key."""
    row = conn.execute(
        "SELECT id FROM keys WHERE sha256 = %s AND revoked_at IS NULL", (_hash(key),)
    ).fetchone()
    return row[0] if row else None


def start_call(conn: psycopg.Connection, key_id: int, tool: str) -> int | Refused:
    """Count a tool call and return its id, or refuse it. Refused calls do not count."""
    with conn.transaction():
        # Calls of one key take turns here, so that two at once cannot both be the last one.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (key_id,))
        for calls, seconds, words in LIMITS:
            row = conn.execute(
                "SELECT ceil(extract(epoch FROM at - clock_timestamp()) + %s)::int FROM usage "
                "WHERE key_id = %s ORDER BY at DESC OFFSET %s LIMIT 1",
                (seconds, key_id, calls - 1),
            ).fetchone()
            if row and row[0] > 0:
                return Refused(
                    f"Limit reached: {calls} calls {words}. Try again in {row[0]} seconds."
                )
        return conn.execute(
            "INSERT INTO usage (key_id, tool, at) VALUES (%s, %s, clock_timestamp()) RETURNING id",
            (key_id, tool),
        ).fetchone()[0]


def end_call(conn: psycopg.Connection, call_id: int, ms: int, chars: int) -> None:
    conn.execute("UPDATE usage SET ms = %s, chars = %s WHERE id = %s", (ms, chars, call_id))

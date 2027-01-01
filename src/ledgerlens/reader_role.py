"""The read-only database role the MCP server connects as, and the checks that keep it so."""

import re

import psycopg
from pgvector.psycopg import register_vector
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from ledgerlens.config import settings

ROLE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
STATEMENT_TIMEOUT_MS = 15_000
CONNECT = {  # how every connection of the reader is opened
    "connect_timeout": 10,
    "options": "-c default_transaction_read_only=on "
    f"-c statement_timeout={STATEMENT_TIMEOUT_MS} "
    "-c idle_in_transaction_session_timeout=60000",
}
# Roles that read or write the server's files or run programs, or write every table.
DANGEROUS_MEMBERSHIPS = (
    "pg_write_all_data",
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
)
_SYSTEM_SCHEMAS = "('pg_catalog', 'information_schema', 'pg_toast')"


class ReaderError(Exception):
    """The reader role is missing, misconfigured or too powerful. The message is safe to show."""


def setup_reader(conn: psycopg.Connection, role: str, password: str) -> None:
    """Create the login role if missing and give it SELECT on the schema, nothing else. Safe to
    repeat: it also resets the password and takes back anything granted beyond SELECT. `conn`
    belongs to the database owner; it is committed here."""
    if not ROLE_NAME.fullmatch(role):
        raise ReaderError("the reader role name must be lower-case letters, digits and _")
    if not password:
        raise ReaderError("LEDGERLENS_READER_PASSWORD is not set")
    ident = sql.Identifier(role)
    (owner, database) = conn.execute("SELECT current_user, current_database()").fetchone()
    if role == owner:
        raise ReaderError("the reader role must not be the owner account")
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    # Utility statements take no bind parameters: the literal is quoted by psycopg.
    attributes = sql.SQL(
        "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT PASSWORD {}"
    ).format(sql.Literal(password))
    verb = "ALTER" if exists else "CREATE"
    conn.execute(sql.SQL("{} ROLE {} {}").format(sql.SQL(verb), ident, attributes))
    for name in DANGEROUS_MEMBERSHIPS:
        if conn.execute("SELECT pg_has_role(%s, %s, 'MEMBER')", (role, name)).fetchone()[0]:
            conn.execute(sql.SQL("REVOKE {} FROM {}").format(sql.Identifier(name), ident))
    statements = [
        "ALTER ROLE {role} SET default_transaction_read_only = on",
        f"ALTER ROLE {{role}} SET statement_timeout = {STATEMENT_TIMEOUT_MS}",
        "GRANT CONNECT ON DATABASE {database} TO {role}",
        # By default every login may connect and create temporary tables: only the owner and the
        # reader need the filings.
        "REVOKE CONNECT, TEMPORARY ON DATABASE {database} FROM PUBLIC",
        "GRANT USAGE ON SCHEMA public TO {role}",
        "REVOKE CREATE ON SCHEMA public FROM {role}",
        "REVOKE CREATE ON DATABASE {database} FROM {role}",
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {role}",
        "GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}",
        # Tables and views the owner creates later (migrations), in this database.
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {role}",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO {role}",
    ]
    for statement in statements:
        conn.execute(sql.SQL(statement).format(role=ident, database=sql.Identifier(database)))
    conn.commit()


def reader_conninfo(role: str | None = None, password: str | None = None) -> str:
    """Connection string for the reader: the host, port and database of DATABASE_URL, and the
    reader's own name and password. The owner's user and password are never carried over."""
    password = password if password is not None else settings.reader_password
    if not password:
        raise ReaderError(
            "LEDGERLENS_READER_PASSWORD is not set. Run `python -m ledgerlens setup-reader` "
            "once (see the README), and put the password in .env or the environment."
        )
    base = conninfo_to_dict(settings.database_url)
    keep = {k: v for k, v in base.items() if k in ("host", "hostaddr", "port", "dbname", "sslmode")}
    return make_conninfo("", user=role or settings.reader_role, password=password, **keep)


def check_reader(conn: psycopg.Connection) -> list[str]:
    """What is wrong with the role this connection runs as: anything that lets it write,
    create, or reach the server's files. Empty when it is a plain read-only role."""
    problems = []
    flags = conn.execute(
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
        "FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    names = ("a superuser", "able to create databases", "able to create roles",
             "a replication role", "able to bypass row security")  # fmt: skip
    problems += [f"the role is {name}" for name, on in zip(names, flags, strict=True) if on]
    for name in DANGEROUS_MEMBERSHIPS:
        if conn.execute("SELECT pg_has_role(current_user, %s, 'USAGE')", (name,)).fetchone()[0]:
            problems.append(f"the role is a member of {name}")
    (writable,) = conn.execute(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS} AND ("
        "(c.relkind IN ('r', 'p', 'v', 'm', 'f') AND ("
        "has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE') "
        "OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE') "
        "OR has_any_column_privilege(c.oid, 'INSERT') OR has_any_column_privilege(c.oid, 'UPDATE')"
        ")) OR (c.relkind = 'S' AND has_sequence_privilege(c.oid, 'UPDATE')))"
    ).fetchone()
    if writable:
        problems.append(f"the role can write to {writable} tables or sequences")
    if conn.execute("SELECT has_schema_privilege('public', 'CREATE')").fetchone()[0]:
        problems.append("the role can create objects in schema public")
    if conn.execute("SELECT has_database_privilege(current_database(), 'CREATE')").fetchone()[0]:
        problems.append("the role can create schemas in the database")
    return problems


def connect_reader(role: str | None = None, password: str | None = None) -> psycopg.Connection:
    """A connection as the reader, read-only, with a server-side statement timeout. It never
    uses the owner account. Raises ReaderError (safe to show) when it cannot connect, and
    checks the role on every connection."""
    conninfo = reader_conninfo(role, password)
    try:
        conn = psycopg.connect(conninfo, **CONNECT)
    except psycopg.OperationalError:
        raise ReaderError(
            "cannot connect to the database as the reader role. Is the database running "
            "(`make db-up`), has `python -m ledgerlens setup-reader` been run, and is "
            "LEDGERLENS_READER_PASSWORD right?"
        ) from None
    try:
        prepare(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def prepare(conn: psycopg.Connection) -> None:
    """Make a new connection of the reader ready for use. Raises ReaderError when its role could
    do more than read."""
    try:
        problems = check_reader(conn)
        conn.rollback()
    except psycopg.Error:
        raise ReaderError("cannot check the privileges of the reader role") from None
    if problems:
        raise ReaderError(
            "refusing to run: " + "; ".join(problems) + ". The server needs a role that can "
            "only SELECT: run `python -m ledgerlens setup-reader`."
        )
    register_vector(conn)
    conn.rollback()
    conn.read_only = True

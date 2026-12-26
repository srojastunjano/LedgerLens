"""The read-only role the MCP server connects as: what setup-reader grants, what the role cannot
do whatever the session settings, and what connect_reader refuses."""

import secrets

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from ledgerlens.config import settings
from ledgerlens.reader_role import (
    ReaderError,
    check_reader,
    connect_reader,
    reader_conninfo,
    setup_reader,
)


def drop_role(url, role):
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(f'DROP OWNED BY "{role}"')
        c.execute(f'DROP ROLE IF EXISTS "{role}"')


@pytest.fixture(scope="module")
def reader(test_url):
    """A throwaway reader role with a unique name (roles belong to the whole server), set up on
    the test database and dropped afterwards."""
    role, password = f"ledgerlens_rd_{secrets.token_hex(5)}", secrets.token_hex(16)
    with psycopg.connect(test_url) as owner:
        setup_reader(owner, role, password)
    yield role, password
    drop_role(test_url, role)


@pytest.fixture
def env(monkeypatch, test_url, reader):
    """The settings point the reader connection at the test database as the throwaway role."""
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("LEDGERLENS_READER_ROLE", reader[0])
    monkeypatch.setenv("LEDGERLENS_READER_PASSWORD", reader[1])


def as_reader(test_url, reader, **kw):
    conninfo = make_conninfo(test_url, user=reader[0], password=reader[1])
    return psycopg.connect(conninfo, autocommit=True, **kw)


def test_the_role_is_a_plain_login_role_that_passes_the_check(test_url, reader):
    role, _ = reader
    with psycopg.connect(test_url) as owner:
        flags = owner.execute(
            "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, "
            "rolbypassrls FROM pg_roles WHERE rolname = %s",
            (role,),
        ).fetchone()
    assert flags == (True, False, False, False, False, False)
    with as_reader(test_url, reader) as c:
        assert check_reader(c) == []


def test_setup_can_run_again_with_a_new_password_and_takes_back_extra_rights(test_url, reader):
    role, _ = reader
    with psycopg.connect(test_url) as owner:
        owner.execute("CREATE TABLE extra_grant_t (x int)")
        owner.execute(f'GRANT INSERT, UPDATE ON extra_grant_t TO "{role}"')
        owner.commit()
        new = secrets.token_hex(16)
        try:
            setup_reader(owner, role, new)  # the role exists already
            setup_reader(owner, role, new)
            with as_reader(test_url, (role, new)) as c:
                assert check_reader(c) == []
                c.execute("SET default_transaction_read_only = off")
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute("INSERT INTO extra_grant_t VALUES (1)")
                assert c.execute("SELECT count(*) FROM extra_grant_t").fetchone() == (0,)
            with pytest.raises(psycopg.OperationalError):  # the old password no longer works
                as_reader(test_url, reader)
        finally:
            owner.execute("DROP TABLE extra_grant_t")
            setup_reader(owner, role, reader[1])


@pytest.mark.parametrize(
    "grant",
    ["GRANT CREATE ON SCHEMA public TO {role}", "GRANT CREATE ON DATABASE {database} TO {role}"],
)
def test_setup_takes_back_create_on_the_schema_and_the_database(test_url, reader, grant):
    role, password = reader
    with psycopg.connect(test_url) as owner:
        database = owner.execute("SELECT current_database()").fetchone()[0]
        owner.execute(grant.format(role=f'"{role}"', database=f'"{database}"'))
        owner.commit()
        with as_reader(test_url, reader) as c:
            assert len(check_reader(c)) == 1  # the grant is in effect
        setup_reader(owner, role, password)
    with as_reader(test_url, reader) as c:
        assert check_reader(c) == []
        c.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("CREATE TABLE intruder (x int)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("CREATE SCHEMA intruder")


def test_later_tables_and_views_are_readable_and_nothing_else(test_url, reader):
    role, _ = reader
    with psycopg.connect(test_url) as owner:
        owner.execute("CREATE TABLE later_t (x int)")
        owner.execute("CREATE VIEW later_v AS SELECT x FROM later_t")
        owner.commit()
        try:
            with as_reader(test_url, reader) as c:
                c.execute("SELECT * FROM later_t")
                c.execute("SELECT * FROM later_v")
                assert check_reader(c) == []
        finally:
            owner.execute("DROP VIEW later_v")
            owner.execute("DROP TABLE later_t")
            owner.commit()


@pytest.mark.parametrize("read_only_off", [False, True])
@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO entities (kind, name, country) VALUES ('company', 'x', 'US')",
        "UPDATE entities SET name = 'x'",
        "DELETE FROM entities",
        "TRUNCATE entities",
        "TRUNCATE documents CASCADE",
        "CREATE TABLE intruder (x int)",
        "CREATE TEMP TABLE intruder (x int)",
        "CREATE SCHEMA intruder",
        "CREATE FUNCTION intruder() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "DROP TABLE entities",
        "ALTER TABLE entities ADD COLUMN intruder int",
        "CREATE ROLE intruder",
        "COPY entities TO PROGRAM 'true'",
        "COPY entities FROM '/etc/hosts'",
        "COPY entities TO '/tmp/ledgerlens_reader_test_out'",
        "SELECT pg_read_file('/etc/hosts')",
        "SELECT pg_ls_dir('/')",
        "SELECT lo_import('/etc/hosts')",
        "ALTER SYSTEM SET work_mem = '1MB'",
        "SELECT setval(pg_get_serial_sequence('entities', 'id'), 1)",
        "CREATE EXTENSION IF NOT EXISTS file_fdw",
    ],
)
def test_the_role_cannot_write_create_or_reach_server_files(
    test_url, reader, statement, read_only_off
):
    with as_reader(test_url, reader) as c:
        if read_only_off:  # the session setting is not the protection: the grants are
            c.execute("SET default_transaction_read_only = off")
            c.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE")
        with pytest.raises(psycopg.Error) as caught:
            c.execute(statement)
        if read_only_off:
            assert isinstance(caught.value, (psycopg.errors.InsufficientPrivilege,))


def test_reader_conninfo_never_carries_the_owner_account(monkeypatch, test_url):
    monkeypatch.setenv("DATABASE_URL", test_url)
    owner = conninfo_to_dict(test_url)
    info = conninfo_to_dict(reader_conninfo("some_reader", "pw-123"))
    assert (info["user"], info["password"]) == ("some_reader", "pw-123")
    assert info["dbname"] == owner["dbname"] and info["port"] == owner["port"]
    assert "ledgerlens_test" in info["dbname"]


def test_connect_reader_is_read_only_with_a_statement_timeout(env):
    with connect_reader() as c:
        assert c.read_only is True
        assert c.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert c.execute("SHOW statement_timeout").fetchone() == ("15s",)
        with pytest.raises(psycopg.errors.QueryCanceled):
            c.execute("SET LOCAL statement_timeout = 50")
            c.execute("SELECT pg_sleep(5)")


def test_connect_reader_without_a_password_stops(monkeypatch, test_url):
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.delenv("LEDGERLENS_READER_PASSWORD", raising=False)
    monkeypatch.setattr("ledgerlens.config.load_dotenv", lambda *a, **k: None, raising=False)
    monkeypatch.setenv("LEDGERLENS_READER_PASSWORD", "")
    with pytest.raises(ReaderError, match="LEDGERLENS_READER_PASSWORD is not set"):
        connect_reader()


def test_a_wrong_password_or_unknown_role_gives_a_message_without_details(env, monkeypatch):
    monkeypatch.setenv("LEDGERLENS_READER_PASSWORD", "wrong-password-xyz")
    with pytest.raises(ReaderError) as caught:
        connect_reader()
    message = str(caught.value)
    assert "wrong-password-xyz" not in message and "password authentication" not in message
    assert "reader role" in message
    monkeypatch.setenv("LEDGERLENS_READER_ROLE", "no_such_role_zz")
    with pytest.raises(ReaderError, match="cannot connect"):
        connect_reader()


def test_the_owner_account_is_refused_as_a_superuser(monkeypatch, test_url):
    owner = conninfo_to_dict(test_url)
    monkeypatch.setenv("DATABASE_URL", test_url)
    monkeypatch.setenv("LEDGERLENS_READER_ROLE", owner["user"])
    monkeypatch.setenv("LEDGERLENS_READER_PASSWORD", owner["password"])
    with pytest.raises(ReaderError, match="refusing to run: the role is a superuser"):
        connect_reader()


@pytest.mark.parametrize(
    "grant, problem",
    [
        ("GRANT INSERT ON entities TO {role}", "can write to"),
        ("GRANT UPDATE (name) ON entities TO {role}", "can write to"),
        ("GRANT TRUNCATE ON documents TO {role}", "can write to"),
        ("GRANT USAGE, UPDATE ON SEQUENCE entities_id_seq TO {role}", "can write to"),
        ("GRANT CREATE ON SCHEMA public TO {role}", "create objects in schema public"),
        ("ALTER ROLE {role} CREATEROLE", "able to create roles"),
        ("ALTER ROLE {role} CREATEDB", "able to create databases"),
        ("ALTER ROLE {role} BYPASSRLS", "bypass row security"),
        ("GRANT pg_write_all_data TO {role}", "pg_write_all_data"),
        ("GRANT pg_read_server_files TO {role}", "pg_read_server_files"),
        ("GRANT pg_execute_server_program TO {role}", "pg_execute_server_program"),
    ],
)
def test_a_role_that_can_write_is_refused(env, test_url, reader, grant, problem):
    role = reader[0]
    with psycopg.connect(test_url, autocommit=True) as owner:
        owner.execute(grant.format(role=f'"{role}"'))
        try:
            with pytest.raises(ReaderError, match="refusing to run") as caught:
                connect_reader()
            assert problem in str(caught.value)
        finally:
            with psycopg.connect(test_url) as repair:
                setup_reader(repair, role, reader[1])
                for name in ("CREATEROLE", "CREATEDB", "BYPASSRLS"):
                    repair.execute(f'ALTER ROLE "{role}" NO{name}')
                repair.execute(f'REVOKE CREATE ON SCHEMA public FROM "{role}"')
                repair.execute(f'REVOKE UPDATE (name) ON entities FROM "{role}"')
                repair.commit()
    with connect_reader() as c:  # and fine again after setup-reader
        assert check_reader(c) == []


@pytest.mark.parametrize("role", ["", "Reader", "a b", "x;drop", "1" * 70, "a-b"])
def test_setup_rejects_bad_role_names(test_url, role):
    with psycopg.connect(test_url) as owner, pytest.raises(ReaderError, match="role name"):
        setup_reader(owner, role, "pw")


def test_setup_needs_a_password_and_will_not_touch_the_owner(test_url):
    with psycopg.connect(test_url) as owner:
        with pytest.raises(ReaderError, match="PASSWORD"):
            setup_reader(owner, "ledgerlens_rd_nopw", "")
        me = owner.execute("SELECT current_user").fetchone()[0]
        with pytest.raises(ReaderError, match="owner account"):
            setup_reader(owner, me, "pw")
    assert settings.reader_role  # the default exists

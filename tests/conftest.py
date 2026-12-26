import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from ledgerlens.config import settings
from ledgerlens.db import connect, migrate


@pytest.fixture(scope="session")
def test_url():
    # Created on the same server as the main database, which is never touched.
    # One database per run, so runs in parallel do not destroy each other.
    db_name = f"ledgerlens_test_{uuid.uuid4().hex[:12]}"
    admin_url = make_conninfo(settings.database_url, dbname="postgres")
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {db_name}")
    try:
        url = make_conninfo(settings.database_url, dbname=db_name)
        migrate(url)
        yield url
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")


@pytest.fixture
def conn(test_url):
    """A connection whose work is rolled back after each test."""
    with connect(test_url) as c:
        yield c
        c.rollback()

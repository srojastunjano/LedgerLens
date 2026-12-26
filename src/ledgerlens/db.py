from pathlib import Path

import psycopg
from pgvector.psycopg import register_vector

from ledgerlens.config import settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def connect(url: str | None = None) -> psycopg.Connection:
    """Open a connection with pgvector types registered. The schema must be migrated."""
    conn = psycopg.connect(url or settings.database_url)
    register_vector(conn)
    return conn


def migrate(url: str | None = None) -> list[str]:
    """Apply migrations/*.sql in filename order, once each. Returns the names applied now."""
    applied_now = []
    # Plain connection: the vector type does not exist until 0001 has run.
    with psycopg.connect(url or settings.database_url) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        conn.commit()
        done = {name for (name,) in conn.execute("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            conn.execute(path.read_text())
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            conn.commit()
            applied_now.append(path.name)
    return applied_now


if __name__ == "__main__":
    applied = migrate()
    print("applied: " + ", ".join(applied) if applied else "up to date")

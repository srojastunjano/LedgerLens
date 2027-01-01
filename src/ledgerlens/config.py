import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")


class Settings:
    """Environment-backed settings, read on access."""

    @property
    def database_url(self) -> str:
        return os.environ.get(
            "DATABASE_URL", "postgresql://ledgerlens:ledgerlens@localhost:5433/ledgerlens"
        )

    @property
    def raw_dir(self) -> Path:
        # A relative path (and the default) means relative to the project, not to where we run.
        return PROJECT_ROOT / os.environ.get("RAW_DIR", "data/raw")

    @property
    def reader_role(self) -> str:
        return os.environ.get("LEDGERLENS_READER_ROLE") or "ledgerlens_reader"

    @property
    def reader_password(self) -> str | None:
        return os.environ.get("LEDGERLENS_READER_PASSWORD") or None

    @property
    def gate_role(self) -> str:
        return os.environ.get("LEDGERLENS_GATE_ROLE") or "ledgerlens_gate"

    @property
    def gate_password(self) -> str | None:
        return os.environ.get("LEDGERLENS_GATE_PASSWORD") or None

    @property
    def domain(self) -> str | None:
        """The public name of the server over HTTP."""
        return os.environ.get("LEDGERLENS_DOMAIN") or None

    @property
    def sec_user_agent(self) -> str:
        value = os.environ.get("SEC_USER_AGENT")
        if not value:
            raise RuntimeError(
                "SEC_USER_AGENT is not set. SEC requires a User-Agent with contact details, "
                'e.g. SEC_USER_AGENT="LedgerLens your-email@example.com" (see .env.example).'
            )
        return value


settings = Settings()

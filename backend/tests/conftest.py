"""The tests always run against a LOCAL test database, never the one in .env.

The tests create and delete users, strategies, instruments and runs, so they must not
touch the app's real database (Supabase). Their database address is TEST_DATABASE_URL:
an environment variable, or a line in the file .env.test next to .env. If unset, it
defaults to a local SQLite WAL test database under .data/srable_test.db.

For SQLite, tables are initialized at session start via Base.metadata.create_all().
For Postgres, migrations are applied via alembic upgrade head.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

BACKEND = Path(__file__).resolve().parents[1]
ENV_TEST_FILES = [BACKEND.parent / ".env.test", BACKEND / ".env.test"]
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DEFAULT_SQLITE_PATH = BACKEND.parent / ".data" / "srable_test.db"
DEFAULT_TEST_MARKET_DATA_DIR = BACKEND.parent / ".data" / "test_market_data"


def _test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if url:
        return url
    for path in ENV_TEST_FILES:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "TEST_DATABASE_URL":
                val = value.strip().strip("'\"")
                if val:
                    return val
    return f"sqlite:///{DEFAULT_SQLITE_PATH.as_posix()}"


def _is_sqlite(url: str) -> bool:
    return urlsplit(url).scheme.startswith("sqlite")


def _point_settings_at_the_test_database() -> str:
    url = _test_database_url()
    if not _is_sqlite(url):
        host = urlsplit(url).hostname
        if host not in LOCAL_HOSTS:
            raise pytest.UsageError(
                f"TEST_DATABASE_URL points at {host}, not this computer. The tests create and "
                "delete data, so they only run against a local database."
            )
    # Environment variables take priority over .env in app.config.settings. This runs
    # before any test module imports the app, so every engine and worker uses it.
    os.environ["DATABASE_URL"] = url
    os.environ["DEBUG"] = "False"  # no printing of every SQL statement
    os.environ.setdefault("MARKET_DATA_DIR", str(DEFAULT_TEST_MARKET_DATA_DIR))
    return url


_TEST_DB_URL = _point_settings_at_the_test_database()


def pytest_sessionstart(session):
    if os.environ.get("MARKET_DATA_DIR") == str(DEFAULT_TEST_MARKET_DATA_DIR):
        if DEFAULT_TEST_MARKET_DATA_DIR.exists():
            shutil.rmtree(DEFAULT_TEST_MARKET_DATA_DIR, ignore_errors=True)
        DEFAULT_TEST_MARKET_DATA_DIR.mkdir(parents=True, exist_ok=True)

    if _is_sqlite(_TEST_DB_URL):
        # Reset default test SQLite file on each test session for clean, repeatable runs.
        raw_path = urlsplit(_TEST_DB_URL).path
        if raw_path and raw_path != "/:memory:":
            # On Windows urlsplit("sqlite:///C:/...") yields "/C:/..."
            if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
                raw_path = raw_path[1:]
            db_file = Path(raw_path)
            if db_file.name == DEFAULT_SQLITE_PATH.name:
                for suffix in ("", "-wal", "-shm"):
                    candidate = Path(f"{db_file}{suffix}")
                    if candidate.exists():
                        candidate.unlink()
        from app.db.init_db import init_db

        init_db()
        return

    # In a separate process: alembic's logging setup would otherwise change the
    # logging of the tests.
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise pytest.UsageError(
            "Could not bring the test database up to date (alembic upgrade head):\n"
            + result.stderr[-3000:]
        )

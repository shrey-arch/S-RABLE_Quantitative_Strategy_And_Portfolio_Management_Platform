# backend/app/db/database.py

from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.config import settings


def _build_engine():
    url = make_url(settings.database_url)
    is_sqlite = url.get_backend_name() == "sqlite"

    if is_sqlite:
        db_path = url.database
        is_memory = not db_path or db_path == ":memory:"
        if not is_memory:
            Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

        engine_kwargs = {
            "echo": settings.debug,
            "future": True,
            "connect_args": {"check_same_thread": False, "timeout": 30},
        }
        # Avoid holding stale snapshot connections across spawned worker processes.
        if not is_memory:
            engine_kwargs["poolclass"] = NullPool

        sqlite_engine = create_engine(settings.database_url, **engine_kwargs)

        @event.listens_for(sqlite_engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.close()

        return sqlite_engine

    return create_engine(
        settings.database_url,
        echo=settings.debug,
        future=True,
        pool_pre_ping=True,
        pool_recycle=300,
    )


engine = _build_engine()

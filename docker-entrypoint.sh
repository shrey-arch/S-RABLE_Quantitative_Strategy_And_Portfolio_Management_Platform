#!/usr/bin/env sh
set -eu

# Allow overriding SQLite location via SQLITE_PATH when DATABASE_URL is not explicitly set
if [ -n "${SQLITE_PATH:-}" ]; then
  export DATABASE_URL="sqlite:///${SQLITE_PATH}"
fi

# Ensure writable runtime directories exist for SQLite WAL, caches, and trained ML artifacts
mkdir -p /app/runtime/artifacts /app/runtime/cache/backtests

# Provide a safe ephemeral JWT secret if SECRET_KEY is not injected via environment/Secrets
if [ -z "${SECRET_KEY:-}" ]; then
  export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
fi

# Populate /app/runtime from the build-time pre-seeded template so uvicorn binds $PORT quickly
if [ ! -f /app/runtime/srable.db ]; then
  if [ -f /app/seed_runtime/srable.db ]; then
    echo "INFO Copying pre-seeded showcase runtime into /app/runtime..."
    cp -a /app/seed_runtime/. /app/runtime/
  else
    echo "INFO Pre-seeded runtime missing; initializing and seeding showcase database..."
    python - <<'PY'
import logging
from sqlalchemy import select
from app.db import SessionLocal, init_db
from app.models import User

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
init_db()
with SessionLocal() as db:
    has_user = db.scalar(select(User.id).limit(1)) is not None

if not has_user:
    logging.info("Database is empty; running showcase seed_demo...")
    from scripts.seed_demo import seed_demo
    seed_demo()
    logging.info("Showcase seed_demo completed.")
else:
    logging.info("Database already populated; skipping seed_demo.")
PY
  fi
fi

# Single worker is required for SQLite WAL + in-process paper matcher / live runner loops
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-7860}" --workers 1

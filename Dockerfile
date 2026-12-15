# ==============================================================================
# Stage 1: Build the React/Vite frontend bundle
# ==============================================================================
FROM node:22-slim AS frontend-builder

WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./

ARG VITE_API_BASE_URL=""
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL}

RUN npm run build

# ==============================================================================
# Stage 2: Python 3.13 slim runtime serving FastAPI + bundled SPA + Parquet data
# ==============================================================================
FROM python:3.13-slim AS runtime

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates && \
    rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend/ /app/backend/
COPY backend/data/market_data/ /app/backend/data/market_data/
COPY --from=frontend-builder /frontend/dist /app/frontend/dist
COPY docker-entrypoint.sh /app/docker-entrypoint.sh

# Normalize CRLF line endings (safe for Windows builds) and configure UID 1000 user for HF Spaces
RUN sed -i 's/\r$//' /app/docker-entrypoint.sh && \
    chmod +x /app/docker-entrypoint.sh && \
    useradd -m -u 1000 user && \
    mkdir -p /app/runtime/artifacts /app/runtime/cache/backtests \
             /app/seed_runtime/artifacts /app/seed_runtime/cache/backtests && \
    chown -R user:user /app/runtime /app/seed_runtime

ENV APP_ENV=production \
    HOST=0.0.0.0 \
    PORT=7860 \
    DATABASE_URL=sqlite:////app/runtime/srable.db \
    MARKET_DATA_DIR=/app/backend/data/market_data \
    MODEL_ARTIFACTS_DIR=/app/runtime/artifacts \
    BACKTEST_CACHE_DIR=/app/runtime/cache/backtests \
    SANDBOX_BACKEND=process \
    BACKTEST_EXECUTION_MODE=thread \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    NUMEXPR_NUM_THREADS=1 \
    VECLIB_MAXIMUM_THREADS=1 \
    ARROW_IO_THREADS=1 \
    MALLOC_CONF=background_thread:false \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/backend

USER user
WORKDIR /app/backend

# Pre-seed SQLite DB, trained regime models, and demo backtest cache at build time
# so container startup binds $PORT in <2s, and verify Linux sandbox execution cleanly.
RUN DATABASE_URL=sqlite:////app/seed_runtime/srable.db \
    MODEL_ARTIFACTS_DIR=/app/seed_runtime/artifacts \
    BACKTEST_CACHE_DIR=/app/seed_runtime/cache/backtests \
    SANDBOX_BACKEND=process \
    python -c "from app.db import engine, init_db; from scripts.seed_demo import seed_demo; init_db(); seed_demo(); conn = engine.raw_connection(); conn.execute('PRAGMA wal_checkpoint(TRUNCATE)'); conn.close(); engine.dispose()" && \
    rm -f /app/seed_runtime/srable.db-wal /app/seed_runtime/srable.db-shm

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request; r = urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"7860\")}/health'); exit(0 if r.status == 200 else 1)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]

---
title: S-RABLE
emoji: 📈
colorFrom: indigo
colorTo: slate
sdk: docker
app_port: 7860
pinned: false
---

# S-RABLE — Quantitative Strategy & Portfolio Management Platform

S-RABLE is a full-stack quantitative research, backtesting, validation, regime modeling, and paper-trading platform built with **FastAPI**, **React 19 / TypeScript / Vite**, **scikit-learn**, and **PyArrow**.

On startup, the showcase container automatically initializes a local SQLite database and seeds a ready-to-explore demo workspace (Nifty 50 instruments, GMM & Random Forest market regime models, 6 pre-run backtests, and a multi-strategy portfolio). Click **Try Demo Account** on `/` or `/login` (or sign in with `demo@srable.dev` / `DemoUser123!`).

## Showcase Architecture ($0/month Single-Container)

- **Single-Origin App (`PORT=7860`):** FastAPI serves both the REST API and the compiled `frontend/dist` SPA on the same origin (iframe-compatible).
- **Bundled Market Data:** Per-ticker OHLCV history for NSE bluechips, `^NSEI`, and `^INDIAVIX` is stored in `backend/data/market_data/*.parquet` and read via `ParquetMarketDataStore` (zero runtime Postgres dependency, zero Git LFS).
- **App State & Artifacts:** SQLite in WAL mode (`PRAGMA busy_timeout=30000`), backtest caches, and trained ML artifacts are stored in `/app/runtime` under UID `1000`.
- **Custom Python Sandbox:** Runs user strategies in an isolated subprocess (`SANDBOX_BACKEND=process`) with AST validation and resource limits.

## Local Run Instructions

### Option 1: Docker Compose (Recommended)

```bash
docker compose up --build
```

Then open [http://localhost:7860](http://localhost:7860) (healthcheck at `/health`).

### Option 2: Manual Local Development

1. **Backend** (from `backend/`):

   ```bash
   pip install -r requirements.txt
   python -m scripts.seed_demo
   uvicorn app.main:app --host 0.0.0.0 --port 7860 --workers 1
   ```

2. **Frontend** (from `frontend/`):

   ```bash
   npm ci
   npm run dev
   ```

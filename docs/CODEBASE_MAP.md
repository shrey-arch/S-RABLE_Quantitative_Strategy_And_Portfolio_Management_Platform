# S-RABLE Codebase Map

> Single-source reference for future development & deployment phases. Read this before searching the repo.

## 1. Architecture Overview
- **Monorepo:** `backend/` (Python FastAPI + Quant/ML engine) + `frontend/` (React 19 + TypeScript + Vite 6 + Tailwind v4).
- **Target Showcase Stack ($0/mo):** Single-origin Docker container on Hugging Face Spaces (`PORT=7860`, 16 GB RAM, iframe-compatible).
  - **Market Data:** Per-ticker Parquet files in `backend/data/market_data/{symbol}.parquet` (no Git LFS, no runtime Postgres queries).
  - **App State:** Local SQLite WAL (`PRAGMA busy_timeout=30000`, initialized via `Base.metadata.create_all()`) — resets cleanly to seeded showcase state on container rebuild.
  - **Frontend:** Built to `frontend/dist` and served on the same origin by FastAPI (`VITE_API_BASE_URL=`).

## 2. Key Backend Files (`backend/app/`)
- **Entry & Config:** `main.py` (FastAPI `app`, `CORSMiddleware`, `lifespan` background loops `matcher_loop` & `runner_loop`, same-origin `frontend/dist` `/assets` mount + SPA fallback), `config/settings.py` (`Settings`, `BASE_DIR`).
- **Database:** `db/database.py` (SQLAlchemy `engine`), `db/session.py` (`SessionLocal`, `get_db`), `db/base.py` (`Base`).
  - *Guardrail:* Models must stay dialect-agnostic (`sa.Uuid`, `sa.JSON` with Postgres `JSONB` variant). Do NOT rewrite historical Postgres migrations under `backend/migrations/versions/`.
- **Market Data & Caching:**
  - `data/loaders/market_dataset_loader.py` (`MarketDatasetLoader`, checks O(1) `get_data_version()` before reading bars), `data/cache/market_dataset_cache.py` (`MarketDatasetCache`).
  - `services/market_data/` (`market_data_service.py`, `importer.py`, `coverage.py`), `repositories/market_data/market_data_repository.py` (`data_version()`).
  - `providers/market_data/yahoo_finance.py` (`YahooFinanceProvider`), `data/calendars/nse.py` (`NSEMarketCalendar`).
- **Backtesting & Validation:**
  - `backtesting/engine.py` (`BacktestEngine`), `backtesting/canonical_result.py`, `backtesting/walk_forward.py`, `backtesting/monte_carlo.py`, `backtesting/regime_stress.py`.
  - `services/backtesting/` (`executor.py` using `multiprocessing` `"spawn"`, `job_runner.py`, `backtest_service.py`, `artifact_manager.py`, `results_analytics.py`, `startup.py`).
  - `services/validation/` (`job.py`, `eligibility.py`, `model_regimes.py`).
- **Regime, Scoring & Portfolio:**
  - `ml/` (`model.py` GMM, `supervised.py` RF/optional XGB, `factors.py`, `scoring.py`, `persistence.py`, `supervised_persistence.py`).
  - `services/regime/service.py` (in-process `classify_stored()` cache keyed on model + data version), `services/scoring/service.py` (`TRAILING_CALENDAR_DAYS=365` / `TRAILING_BARS=60` bound), `services/portfolio/user_portfolio.py`, `services/portfolio_backtest/service.py`.
- **Paper & Live Paper Trading:**
  - `services/paper/` (`service.py`, `matcher.py` `IDLE_INTERVAL_SECONDS=300` + `wake_matcher()`, `deployments.py`, `quotes.py`, `charges.py`, `clock.py`).
  - `services/live/` (`worker.py` `runner_loop` `IDLE_TICK_SECONDS=15.0` + `wake_runner()`, `runner.py` `LiveRunner`, `store.py`, `sessions.py`, `feed.py`).
- **Custom Python Strategy Sandbox:**
  - `sandbox/` (`strategy.py` `SandboxStrategy`, `runner.py`, `guard.py`, `child.py`, `limits.py`). Defaults to `settings.sandbox_backend` and runs via `subprocess.Popen` (`SANDBOX_BACKEND=process` in container).
- **API Routers (`backend/app/api/`):** `health` (`GET /health`), `auth`, `users`, `brokers`, `strategies`, `sandbox`, `instruments`, `market_data`, `indicators`, `executions` (`GET /executions` trims heavy `execution_metrics` blobs; `GET /executions/{id}` returns full payload), `backtesting`, `validation`, `regime`, `scoring`, `records`, `orders`, `trades`, `positions`, `portfolio`, `portfolio_backtest`, `notifications`, `paper`, `live`.
- **Scripts (`backend/scripts/`):** `seed_market_data.py`, `seed_demo.py`, `check_nse_calendar.py`, `remove_placeholder_bars.py`, `run_paper_daily.py`.

## 3. Key Frontend Files (`frontend/src/`)
- **API Client:** `api/client.ts` (`openapi-fetch` + JWT `Bearer` middleware), `api/token.ts` (sessionStorage with in-memory fallback for iframes), `api/api-prefixes.ts` (`API_PREFIXES` proxy list including `/health`), `api/schema.d.ts` (generated from `frontend/openapi/openapi.json`).
- **Routing & Auth:** `app/router.tsx`, `app/routes.ts`, `features/auth/auth-context.tsx`, `features/auth/demo.ts` (`DEMO_ACCOUNT`), `features/landing/LandingPage.tsx`, `features/auth/LoginPage.tsx` (1-click "Try Demo Account" on `/` and `/login`).
- **Dashboard & Core Pages:** `features/dashboard/DashboardPage.tsx` (mounts `RegimeWidget`, `TopStrategiesWidget`, `LatestVerdictsWidget`, `LiveSessionsWidget`), `features/instruments/InstrumentDetailPage.tsx`, `features/backtests/`, `features/results/`, `features/validation/`, `features/regime/`, `features/scoring/`, `features/portfolio-backtests/`, `features/live/`.

## 4. Migration Phase Roadmap (`deploy-showcase` branch)
- **Phase A:** `ParquetMarketDataStore` + `yfinance` Parquet seeder (`^NSEI`, `^INDIAVIX`, 20–25 Nifty 50 stocks) + dialect-agnostic ORM & SQLite WAL (`busy_timeout=30000`) + `seed_demo.py`.
- **Phase B:** Fix `MarketDatasetLoader` cache-bypass, optimize `regime`/`scoring` caching & `GET /executions` payload bloat (check `schema.d.ts` + frontend first), throttle idle `runner_loop`/`matcher_loop`, wire `/health`, serve `frontend/dist` from FastAPI, add 1-click "Try Demo Account" UX, iframe-safe auth/CORS.
- **Phase C:** Frontend build + local `pytest` + end-to-end backtest/UI verification.
- **Phase D:** Multi-stage `Dockerfile`, `docker-compose.yml`, `.env.example`, Hugging Face Spaces `README.md` manifest.

## 5. Deployment & Packaging Files (Root & Backend)
- **`Dockerfile`:** Two-stage build (`node:22-slim` frontend build to `/app/frontend/dist`, `python:3.13-slim` runtime as UID `1000` `user` with writable `/app/runtime` for SQLite WAL, caches, and ML artifacts).
- **`docker-entrypoint.sh`:** Normalizes runtime dirs, sets fallback `SECRET_KEY` if unset, idempotently runs `init_db()` + `scripts.seed_demo` when `users` table is empty, and launches `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1`.
- **`.dockerignore`:** Excludes `.git`, `node_modules`, `.venv`, `__pycache__`, local `*.db`/`*.sqlite*`, `.data`, `.cache`, `frontend/dist`, and `.env` from Docker build context.
- **`docker-compose.yml`:** One-command local container reproduction on port `7860` with persistent `srable_runtime` volume mounted at `/app/runtime`.
- **`backend/requirements.txt`:** Clean production Python dependencies installed by `Dockerfile` (without dev/test or Postgres-only packages).
- **`.env.example`:** Showcase environment template (`DATABASE_URL`, `SQLITE_PATH`, `MARKET_DATA_DIR`, `SANDBOX_BACKEND=process`, `SECRET_KEY`).
- **`README.md`:** Hugging Face Spaces Docker SDK YAML frontmatter (`sdk: docker`, `app_port: 7860`) and local/container run guide.

# S-RABLE Project Instructions

- **Codebase Reference:** Read `docs/CODEBASE_MAP.md` first instead of scanning the repository tree.
- **Branch & Target:** Working on `deploy-showcase` for a `$0/month` Hugging Face Spaces single-container showcase (`FastAPI` + `frontend/dist` + bundled Parquet market data + local SQLite WAL).
- **Database Rules:**
  - Do NOT modify the 21 historical Postgres migrations in `backend/migrations/versions/`.
  - Keep SQLAlchemy models dialect-agnostic (`sa.Uuid`, `sa.JSON().with_variant(JSONB, "postgresql")`) and initialize SQLite via `Base.metadata.create_all()` with `WAL` mode and `busy_timeout=30000`.
  - Market data (`market_data` OHLCV) is served from per-ticker Parquet files in `backend/data/market_data/{symbol}.parquet` — never add runtime Postgres/Supabase dependencies or Git LFS.
- **Safety:** Always check `frontend/src/api/schema.d.ts` and frontend callers before changing API response schemas. Ensure HF Spaces direct URL and iframe compatibility.

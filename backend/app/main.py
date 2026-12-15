from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.auth.routes import router as auth_router
from app.api.health.routes import router as health_router
from app.api.users.routes import router as users_router
from app.api.brokers.routes import router as brokers_router
from app.api.strategies.routes import router as strategies_router
from app.api.sandbox.routes import router as sandbox_router
from app.api.strategies.registry_routes import router as strategy_registry_router
from app.api.instruments.routes import router as instruments_router
from app.api.market_data.routes import router as market_data_router
from app.api.indicators.routes import router as indicators_router
from app.api.indicators.routes import series_router as indicator_series_router
from app.api.executions.routes import router as executions_router
from app.api.backtesting.routes import router as backtesting_router
from app.api.validation.routes import router as validation_router
from app.api.regime.routes import router as regime_router
from app.api.scoring.routes import router as scoring_router
from app.api.records.routes import router as records_router
from app.api.orders.routes import router as orders_router
from app.api.trades.routes import router as trades_router
from app.api.positions.routes import router as positions_router
from app.api.portfolio.routes import router as portfolio_router
from app.api.notifications.routes import router as notifications_router
from app.api.paper.routes import router as paper_router
from app.api.live.routes import router as live_router
from app.api.portfolio_backtest.routes import router as portfolio_backtest_router
from app.config import settings
from app.config.settings import BASE_DIR


@asynccontextmanager
async def lifespan(_: FastAPI):
    from app.db import init_db
    from app.services.backtesting.startup import fail_stranded_backtests
    from app.services.regime.service import fail_stranded_training

    try:
        init_db()
        fail_stranded_backtests()
        fail_stranded_training()
    except Exception:  # the API must still start if the database is not ready
        import logging

        logging.getLogger(__name__).exception("Could not check for stranded runs.")
    matcher = None
    if settings.paper_matcher_enabled:
        import asyncio

        from app.services.paper.matcher import matcher_loop

        matcher = asyncio.create_task(matcher_loop())
    live = None
    if settings.live_runner_enabled:
        import asyncio

        from app.services.live.worker import runner_loop

        live = asyncio.create_task(runner_loop())
    yield
    if matcher is not None:
        matcher.cancel()
    if live is not None:
        live.cancel()


app = FastAPI(
    title=settings.app_name,
    debug=settings.debug,
    lifespan=lifespan,
)

# Allow direct *.hf.space, HF iframe parent, and local Vite origins while keeping
# Bearer-token auth (no cookies, no X-Frame-Options restriction).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(brokers_router)
app.include_router(strategies_router)
app.include_router(sandbox_router)
app.include_router(strategy_registry_router)
app.include_router(instruments_router)
app.include_router(market_data_router)
app.include_router(indicators_router)
app.include_router(indicator_series_router)
app.include_router(executions_router)
app.include_router(backtesting_router)
app.include_router(validation_router)
app.include_router(regime_router)
app.include_router(scoring_router)
app.include_router(records_router)
app.include_router(orders_router)
app.include_router(trades_router)
app.include_router(positions_router)
app.include_router(portfolio_router)
app.include_router(portfolio_backtest_router)
app.include_router(live_router)
app.include_router(notifications_router)
app.include_router(paper_router)

FRONTEND_DIST_DIR = (BASE_DIR / "frontend" / "dist").resolve()
FRONTEND_INDEX = FRONTEND_DIST_DIR / "index.html"

if FRONTEND_INDEX.is_file():
    assets_dir = FRONTEND_DIST_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="frontend-assets")

    @app.get("/", include_in_schema=False)
    def spa_root():
        return FileResponse(FRONTEND_INDEX)

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str):
        candidate = (FRONTEND_DIST_DIR / full_path).resolve()
        if full_path and candidate.is_relative_to(FRONTEND_DIST_DIR) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(FRONTEND_INDEX)
else:
    @app.get("/")
    def home():
        return {
            "message": f"Welcome to {settings.app_name}!"
        }

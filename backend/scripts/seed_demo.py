"""Idempotent showcase database seeder (demo user, strategies, regime models, backtests).

Runs offline against local SQLite + bundled Parquet files (no live Yahoo Finance calls).

Usage (from backend/):
  python -m scripts.seed_demo
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.data.parquet_store import get_market_data_store
from app.db import SessionLocal, init_db
from app.enums import (
    AccountStatus,
    ExecutionStatus,
    ExecutionType,
    StrategyType,
    Timeframe,
)
from app.models import (
    Execution,
    Instrument,
    PaperAccount,
    Portfolio,
    PortfolioHolding,
    RegimeModelRecord,
    Strategy,
    User,
)
from app.models.portfolio import portfolio_executions
from app.services.backtesting.backtest_service import BacktestService
from app.services.regime import service as regime_service
from app.strategies.factory import build_strategy, instrument_layout
from scripts.seed_market_data import ensure_showcase_instruments

logger = logging.getLogger(__name__)

DEMO_EMAIL = "demo@srable.dev"
DEMO_PASSWORD = "DemoUser123!"
DEMO_NAME = "Aarav Mehta (Demo)"

NO_CODE_EMA_CONFIG = {
    "parameters": {"initial_capital": 100000},
    "indicators": [
        {"name": "ema_fast", "type": "EMA", "parameters": {"window": 20}},
        {"name": "ema_slow", "type": "EMA", "parameters": {"window": 50}},
    ],
    "entry_conditions": [
        {
            "left": {"type": "indicator", "name": "ema_fast", "output": "value"},
            "operator": ">",
            "right": {"type": "indicator", "name": "ema_slow", "output": "value"},
        }
    ],
    "exit_conditions": [
        {
            "left": {"type": "indicator", "name": "ema_fast", "output": "value"},
            "operator": "<",
            "right": {"type": "indicator", "name": "ema_slow", "output": "value"},
        }
    ],
}

CUSTOM_PYTHON_CODE = '''import numpy as np


def generate_signal(context):
    """Mean-reversion + trend filter using RSI(14) and SMA(50)."""
    rsi = context.indicator("RSI", window=14)
    sma = context.indicator("SMA", window=50)
    if rsi is None or sma is None:
        return "HOLD"

    if context.bar.close > sma and rsi < 42:
        return "BUY"
    if rsi > 68 or context.bar.close < sma * 0.97:
        return "EXIT"
    return "HOLD"
'''


def ensure_demo_user(db: Session) -> User:
    user = db.scalar(select(User).where(User.email == DEMO_EMAIL))
    if user is None:
        user = User(
            full_name=DEMO_NAME,
            email=DEMO_EMAIL,
            password_hash=hash_password(DEMO_PASSWORD),
            account_status=AccountStatus.ACTIVE,
            email_verified=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    account = db.scalar(select(PaperAccount).where(PaperAccount.user_id == user.id))
    if account is None:
        account = PaperAccount(
            user_id=user.id,
            initial_cash=Decimal("1000000.00"),
            cash=Decimal("1000000.00"),
            realised_pnl=Decimal("0.00"),
            total_charges=Decimal("0.00"),
            slippage_bps=5.0,
            brokerage_per_order=Decimal("20.00"),
            watchlist=["RELIANCE", "TCS", "HDFCBANK", "INFY"],
            reset_count=0,
        )
        db.add(account)
        db.commit()
    return user


def ensure_demo_strategies(db: Session, user: User) -> dict[str, Strategy]:
    specs = [
        (
            "Nifty Momentum Trend",
            "Core SMA trend-following momentum template on Reliance Industries.",
            StrategyType.PYTHON,
            {"parameters": {"template": "momentum", "lookback": 20}},
            None,
        ),
        (
            "HDFC Mean Reversion",
            "Rolling Z-score mean-reversion template on HDFC Bank.",
            StrategyType.PYTHON,
            {
                "parameters": {
                    "template": "mean_reversion",
                    "lookback": 20,
                    "entry_threshold": 1.5,
                    "exit_threshold": 0.25,
                }
            },
            None,
        ),
        (
            "IT Pair Stat-Arb (TCS / INFY)",
            "Two-leg statistical arbitrage pair between TCS and Infosys.",
            StrategyType.PYTHON,
            {
                "parameters": {
                    "template": "statistical_arbitrage",
                    "lookback": 30,
                    "entry_threshold": 2.0,
                    "exit_threshold": 0.5,
                }
            },
            None,
        ),
        (
            "Bluechip Tactical Rotation",
            "Cross-sectional momentum rotation across top NSE large-caps.",
            StrategyType.PYTHON,
            {
                "parameters": {
                    "template": "tactical_asset_allocation",
                    "lookback": 60,
                    "top_k": 3,
                }
            },
            None,
        ),
        (
            "EMA Trend Crossover (No-Code)",
            "Visual no-code rule strategy: long when EMA(20) > EMA(50).",
            StrategyType.NO_CODE,
            NO_CODE_EMA_CONFIG,
            None,
        ),
        (
            "Custom RSI Pullback (Python)",
            "Sandboxed Python strategy buying RSI(14) pullbacks above SMA(50).",
            StrategyType.PYTHON,
            {"parameters": {}},
            CUSTOM_PYTHON_CODE,
        ),
    ]

    existing = {
        s.name: s
        for s in db.scalars(select(Strategy).where(Strategy.user_id == user.id)).all()
    }
    out: dict[str, Strategy] = {}
    for name, description, stype, config, code in specs:
        strategy = existing.get(name)
        if strategy is None:
            strategy = Strategy(
                user_id=user.id,
                name=name,
                description=description,
                strategy_type=stype,
                strategy_config=config,
                python_code=code,
                version=1,
                is_active=True,
            )
            db.add(strategy)
            db.commit()
            db.refresh(strategy)
        out[name] = strategy
    return out


def ensure_demo_regime_models(
    db: Session,
    user: User,
    instruments: dict[str, Instrument],
) -> None:
    """Train GMM and RF regime models if none are READY and NIFTY50 Parquet exists."""
    ready = db.scalars(
        select(RegimeModelRecord).where(RegimeModelRecord.status == regime_service.READY)
    ).all()
    if ready:
        return

    store = get_market_data_store()
    nifty = instruments.get("NIFTY50")
    vix = instruments.get("INDIAVIX")
    if nifty is None or store.count_bars(symbol="NIFTY50", timeframe=Timeframe.ONE_DAY) < 300:
        logger.warning("Skipping regime model seeding: NIFTY50 Parquet bars unavailable.")
        return

    gmm_record = RegimeModelRecord(
        number=regime_service.next_number(db),
        status=regime_service.TRAINING,
        model_version=regime_service.model_version_for("GMM"),
        model_kind="GMM",
        instrument_id=nifty.id,
        vix_instrument_id=None,
        trained_by_user_id=user.id,
        settings={
            "instrument_id": str(nifty.id),
            "start_date": None,
            "end_date": None,
            "random_state": 42,
            "model_kind": "GMM",
            "volatility_window": 20,
            "trend_window": 200,
            "candidate_components": [2, 3, 4],
        },
    )
    db.add(gmm_record)
    db.commit()
    db.refresh(gmm_record)
    regime_service.train_model(gmm_record.id)

    has_vix = vix is not None and store.count_bars(symbol="INDIAVIX", timeframe=Timeframe.ONE_DAY) >= 300
    if store.count_bars(symbol="NIFTY50", timeframe=Timeframe.ONE_DAY) >= 800:
        rf_record = RegimeModelRecord(
            number=regime_service.next_number(db),
            status=regime_service.TRAINING,
            model_version=regime_service.model_version_for("RF"),
            model_kind="RF",
            instrument_id=nifty.id,
            vix_instrument_id=vix.id if has_vix else None,
            trained_by_user_id=user.id,
            settings={
                "instrument_id": str(nifty.id),
                "start_date": None,
                "end_date": None,
                "random_state": 42,
                "model_kind": "RF",
                "horizon_days": 20,
                "vix_instrument_id": str(vix.id) if has_vix else None,
            },
        )
        db.add(rf_record)
        db.commit()
        db.refresh(rf_record)
        regime_service.train_model(rf_record.id)


def _run_demo_backtest(
    db: Session,
    *,
    strategy: Strategy,
    strategy_key: str,
    strategy_config: dict | None,
    parameters: dict,
    primary_instrument: Instrument,
    other_instruments: list[Instrument] | None = None,
    start_ts: datetime,
    end_ts: datetime,
    capital: float = 500_000.0,
    quantity: int = 25,
) -> Execution | None:
    existing = db.scalar(
        select(Execution).where(
            Execution.strategy_id == strategy.id,
            Execution.execution_type == ExecutionType.BACKTEST,
            Execution.status == ExecutionStatus.COMPLETED,
        )
    )
    if existing is not None:
        return existing

    store = get_market_data_store()
    if store.count_bars(symbol=primary_instrument.symbol, timeframe=Timeframe.ONE_DAY) < 60:
        return None

    other_ids = [inst.id for inst in (other_instruments or [])]
    run_settings = {
        "strategy_key": strategy_key,
        "start_timestamp": start_ts.isoformat(),
        "end_timestamp": end_ts.isoformat(),
        "quantity": quantity,
        "other_instrument_ids": [str(i) for i in other_ids],
        "slippage_bps": 5.0,
        "brokerage_rate": 0.0003,
        "strategy_version": strategy.version,
        "engine_version": "1.3",
    }
    if strategy.strategy_type == StrategyType.NO_CODE:
        run_settings["rules"] = strategy.strategy_config
    if strategy.python_code:
        run_settings["python_code"] = strategy.python_code

    execution = Execution(
        strategy_id=strategy.id,
        broker_account_id=None,
        instrument_id=primary_instrument.id,
        execution_type=ExecutionType.BACKTEST,
        status=ExecutionStatus.PENDING,
        timeframe=Timeframe.ONE_DAY.value,
        initial_capital=capital,
        execution_config=parameters,
        run_settings=run_settings,
    )
    db.add(execution)
    db.commit()
    db.refresh(execution)

    built = build_strategy(strategy_key, strategy_config)
    BacktestService(db).run(
        execution=execution,
        strategy=built,
        start_timestamp=start_ts,
        end_timestamp=end_ts,
        quantity=quantity,
        strategy_key=strategy_key,
        other_instrument_ids=other_ids or None,
        instrument_layout=instrument_layout(strategy_key),
    )
    db.refresh(execution)
    return execution


def ensure_demo_backtests_and_portfolio(
    db: Session,
    user: User,
    strategies: dict[str, Strategy],
    instruments: dict[str, Instrument],
) -> None:
    end_ts = datetime.now(timezone.utc)
    start_ts = end_ts - timedelta(days=365 * 3)

    completed: list[Execution] = []
    run_specs = [
        ("Nifty Momentum Trend", "momentum", {"lookback": 20}, {"lookback": 20}, "RELIANCE", []),
        (
            "HDFC Mean Reversion",
            "mean_reversion",
            {"lookback": 20, "entry_threshold": 1.5, "exit_threshold": 0.25},
            {"lookback": 20, "entry_threshold": 1.5, "exit_threshold": 0.25},
            "HDFCBANK",
            [],
        ),
        (
            "IT Pair Stat-Arb (TCS / INFY)",
            "statistical_arbitrage",
            {"lookback": 30, "entry_threshold": 2.0, "exit_threshold": 0.5},
            {"lookback": 30, "entry_threshold": 2.0, "exit_threshold": 0.5},
            "TCS",
            ["INFY"],
        ),
        (
            "Bluechip Tactical Rotation",
            "tactical_asset_allocation",
            {"lookback": 60, "top_k": 3},
            {"lookback": 60, "top_k": 3},
            "RELIANCE",
            ["TCS", "HDFCBANK", "INFY"],
        ),
        (
            "EMA Trend Crossover (No-Code)",
            "no_code_rules",
            NO_CODE_EMA_CONFIG,
            {},
            "ICICIBANK",
            [],
        ),
        (
            "Custom RSI Pullback (Python)",
            "python",
            {"code": CUSTOM_PYTHON_CODE, "params": {}},
            {},
            "SBIN",
            [],
        ),
    ]

    for sname, skey, sconfig, params, primary_sym, other_syms in run_specs:
        strategy = strategies.get(sname)
        primary = instruments.get(primary_sym)
        if strategy is None or primary is None:
            continue
        others = [instruments[sym] for sym in other_syms if sym in instruments]
        if len(others) != len(other_syms):
            continue
        exe = _run_demo_backtest(
            db,
            strategy=strategy,
            strategy_key=skey,
            strategy_config=sconfig,
            parameters=params,
            primary_instrument=primary,
            other_instruments=others,
            start_ts=start_ts,
            end_ts=end_ts,
        )
        if exe is not None:
            completed.append(exe)

    portfolio = db.scalar(select(Portfolio).where(Portfolio.user_id == user.id))
    if portfolio is None:
        portfolio = Portfolio(
            user_id=user.id,
            name="Core NSE Multi-Strategy Portfolio",
            description="Showcase portfolio combining momentum, mean-reversion, and rotation sleeves.",
            initial_capital=Decimal("1000000.00"),
            cash_balance=Decimal("325000.00"),
        )
        db.add(portfolio)
        db.commit()
        db.refresh(portfolio)

        for exe in completed[:3]:
            db.execute(
                portfolio_executions.insert().values(
                    portfolio_id=portfolio.id,
                    execution_id=exe.id,
                )
            )
        for asset, qty, avg_px in (
            ("RELIANCE-EQ", 120, Decimal("2480.00")),
            ("HDFCBANK-EQ", 150, Decimal("1620.00")),
            ("ICICIBANK-EQ", 140, Decimal("1085.00")),
        ):
            db.add(
                PortfolioHolding(
                    portfolio_id=portfolio.id,
                    asset=asset,
                    quantity=qty,
                    average_price=avg_px,
                    current_price=avg_px,
                )
            )
        db.commit()


def seed_demo() -> None:
    init_db()
    with SessionLocal() as db:
        instruments = ensure_showcase_instruments(db)
        user = ensure_demo_user(db)
        strategies = ensure_demo_strategies(db, user)
        ensure_demo_regime_models(db, user, instruments)
        ensure_demo_backtests_and_portfolio(db, user, strategies, instruments)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    seed_demo()
    print(f"Demo showcase seeded cleanly (user: {DEMO_EMAIL} / {DEMO_PASSWORD}).")


if __name__ == "__main__":
    main()

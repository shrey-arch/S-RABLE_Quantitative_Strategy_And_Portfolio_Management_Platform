"""Seed or register historical NSE OHLCV data as per-ticker Parquet files.

Usage (from backend/):
  python -m scripts.seed_market_data                # Download missing tickers from 2010-01-01
  python -m scripts.seed_market_data --force        # Re-download all showcase tickers
  python -m scripts.seed_market_data --register-only # Register instruments in DB without network
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import pandas as pd
import yfinance as yf
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.data.calendars import NSEMarketCalendar
from app.data.parquet_store import PARQUET_COLUMNS, ParquetMarketDataStore, get_market_data_store
from app.db import SessionLocal, init_db
from app.enums import Exchange, InstrumentType, Timeframe
from app.models import Instrument
from app.services.market_data.coverage import IST, trading_date

logger = logging.getLogger(__name__)

MAX_VOLUME = 2_147_483_647
DEFAULT_START = date(2010, 1, 1)
_CALENDAR = NSEMarketCalendar()


@dataclass(frozen=True)
class InstrumentSeed:
    symbol: str
    yahoo_symbol: str
    trading_symbol: str
    name: str
    instrument_type: InstrumentType
    tick_size: float = 0.05


SHOWCASE_INSTRUMENTS: tuple[InstrumentSeed, ...] = (
    InstrumentSeed("NIFTY50", "^NSEI", "NIFTY50", "Nifty 50 Index", InstrumentType.INDEX),
    InstrumentSeed("INDIAVIX", "^INDIAVIX", "INDIAVIX", "India VIX Index", InstrumentType.INDEX),
    InstrumentSeed("RELIANCE", "RELIANCE.NS", "RELIANCE-EQ", "Reliance Industries Ltd", InstrumentType.EQUITY),
    InstrumentSeed("TCS", "TCS.NS", "TCS-EQ", "Tata Consultancy Services Ltd", InstrumentType.EQUITY),
    InstrumentSeed("HDFCBANK", "HDFCBANK.NS", "HDFCBANK-EQ", "HDFC Bank Ltd", InstrumentType.EQUITY),
    InstrumentSeed("INFY", "INFY.NS", "INFY-EQ", "Infosys Ltd", InstrumentType.EQUITY),
    InstrumentSeed("ICICIBANK", "ICICIBANK.NS", "ICICIBANK-EQ", "ICICI Bank Ltd", InstrumentType.EQUITY),
    InstrumentSeed("HINDUNILVR", "HINDUNILVR.NS", "HINDUNILVR-EQ", "Hindustan Unilever Ltd", InstrumentType.EQUITY),
    InstrumentSeed("ITC", "ITC.NS", "ITC-EQ", "ITC Ltd", InstrumentType.EQUITY),
    InstrumentSeed("SBIN", "SBIN.NS", "SBIN-EQ", "State Bank of India", InstrumentType.EQUITY),
    InstrumentSeed("BHARTIARTL", "BHARTIARTL.NS", "BHARTIARTL-EQ", "Bharti Airtel Ltd", InstrumentType.EQUITY),
    InstrumentSeed("KOTAKBANK", "KOTAKBANK.NS", "KOTAKBANK-EQ", "Kotak Mahindra Bank Ltd", InstrumentType.EQUITY),
    InstrumentSeed("LT", "LT.NS", "LT-EQ", "Larsen & Toubro Ltd", InstrumentType.EQUITY),
    InstrumentSeed("AXISBANK", "AXISBANK.NS", "AXISBANK-EQ", "Axis Bank Ltd", InstrumentType.EQUITY),
    InstrumentSeed("ASIANPAINT", "ASIANPAINT.NS", "ASIANPAINT-EQ", "Asian Paints Ltd", InstrumentType.EQUITY),
    InstrumentSeed("MARUTI", "MARUTI.NS", "MARUTI-EQ", "Maruti Suzuki India Ltd", InstrumentType.EQUITY),
    InstrumentSeed("SUNPHARMA", "SUNPHARMA.NS", "SUNPHARMA-EQ", "Sun Pharmaceutical Industries Ltd", InstrumentType.EQUITY),
    InstrumentSeed("TITAN", "TITAN.NS", "TITAN-EQ", "Titan Company Ltd", InstrumentType.EQUITY),
    InstrumentSeed("ULTRACEMCO", "ULTRACEMCO.NS", "ULTRACEMCO-EQ", "UltraTech Cement Ltd", InstrumentType.EQUITY),
    InstrumentSeed("BAJFINANCE", "BAJFINANCE.NS", "BAJFINANCE-EQ", "Bajaj Finance Ltd", InstrumentType.EQUITY),
    InstrumentSeed("WIPRO", "WIPRO.NS", "WIPRO-EQ", "Wipro Ltd", InstrumentType.EQUITY),
    InstrumentSeed("NESTLEIND", "NESTLEIND.NS", "NESTLEIND-EQ", "Nestle India Ltd", InstrumentType.EQUITY),
    InstrumentSeed("NTPC", "NTPC.NS", "NTPC-EQ", "NTPC Ltd", InstrumentType.EQUITY),
    InstrumentSeed("POWERGRID", "POWERGRID.NS", "POWERGRID-EQ", "Power Grid Corporation of India Ltd", InstrumentType.EQUITY),
)


def ensure_showcase_instruments(db: Session) -> dict[str, Instrument]:
    """Idempotently ensure all showcase instruments exist in the database."""
    existing = {
        inst.trading_symbol: inst
        for inst in db.scalars(select(Instrument)).all()
    }
    by_symbol: dict[str, Instrument] = {}
    created = 0
    for item in SHOWCASE_INSTRUMENTS:
        inst = existing.get(item.trading_symbol)
        if inst is None:
            inst = Instrument(
                symbol=item.symbol,
                trading_symbol=item.trading_symbol,
                name=item.name,
                exchange=Exchange.NSE,
                instrument_type=item.instrument_type,
                isin=None,
                lot_size=1,
                tick_size=item.tick_size,
                is_active=True,
            )
            db.add(inst)
            created += 1
        by_symbol[item.symbol] = inst

    if created:
        db.commit()
        for inst in by_symbol.values():
            db.refresh(inst)
    return by_symbol


def _is_closed_placeholder(ts: datetime, volume: int) -> bool:
    day = trading_date(ts)
    return (
        volume == 0
        and day.year in _CALENDAR.known_holiday_years
        and not _CALENDAR.is_trading_day(day)
        and not _CALENDAR.is_special_session(day)
    )


def _fetch_cleaned_dataframe(yahoo_symbol: str, start: date, end: date) -> pd.DataFrame:
    start_dt = datetime.combine(start, time.min, tzinfo=IST)
    end_dt = datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST)

    raw = yf.download(
        yahoo_symbol,
        start=start_dt,
        end=end_dt,
        interval="1d",
        auto_adjust=False,
        progress=False,
    )
    if raw is None or raw.empty:
        return pd.DataFrame(columns=PARQUET_COLUMNS)

    if isinstance(raw.columns, pd.MultiIndex):
        raw.columns = raw.columns.get_level_values(0)

    now_utc = datetime.now(timezone.utc)
    rows: list[dict] = []
    for ts, row in raw.iterrows():
        prices = [row.get("Open"), row.get("High"), row.get("Low"), row.get("Close")]
        if any(pd.isna(v) for v in prices):
            continue
        o, h, l, c = (float(v) for v in prices)
        if min(o, h, l, c) <= 0:
            continue
        if h < max(l, o, c) or l > min(o, c):
            continue
        vol_raw = row.get("Volume")
        volume = 0 if pd.isna(vol_raw) else int(vol_raw)
        if volume < 0 or volume > MAX_VOLUME:
            continue

        stamp = pd.Timestamp(ts)
        stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
        py_ts = stamp.to_pydatetime()
        if _is_closed_placeholder(py_ts, volume):
            continue

        rows.append(
            {
                "timestamp": py_ts,
                "timeframe": Timeframe.ONE_DAY.value,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": volume,
                "created_at": now_utc,
            }
        )

    return pd.DataFrame(rows, columns=PARQUET_COLUMNS)


def seed_market_data(
    *,
    start_date: date = DEFAULT_START,
    end_date: date | None = None,
    force: bool = False,
    register_only: bool = False,
    store: ParquetMarketDataStore | None = None,
) -> dict[str, int]:
    init_db()
    store = store or get_market_data_store()
    end_date = end_date or datetime.now(IST).date()

    with SessionLocal() as db:
        ensure_showcase_instruments(db)

    counts: dict[str, int] = {}
    if register_only:
        for item in SHOWCASE_INSTRUMENTS:
            counts[item.symbol] = store.count_bars(symbol=item.symbol, timeframe=Timeframe.ONE_DAY)
        return counts

    for item in SHOWCASE_INSTRUMENTS:
        path = store.path_for(item.symbol)
        if path.exists() and not force:
            count = store.count_bars(symbol=item.symbol, timeframe=Timeframe.ONE_DAY)
            counts[item.symbol] = count
            print(f"[skip] {item.symbol:12s} ({count} bars, {path.stat().st_size / 1024:.1f} KB)")
            continue

        df = _fetch_cleaned_dataframe(item.yahoo_symbol, start_date, end_date)
        if df.empty:
            print(f"[warn] {item.symbol:12s} returned 0 valid bars from {item.yahoo_symbol}")
            counts[item.symbol] = 0
            continue

        written = store.write_frame(item.symbol, df)
        size_kb = written.stat().st_size / 1024
        counts[item.symbol] = len(df)
        print(f"[ok]   {item.symbol:12s} -> {len(df)} bars ({size_kb:.1f} KB) [{written.name}]")

    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed showcase NSE Parquet market data.")
    parser.add_argument("--start", default=DEFAULT_START.isoformat(), help="Start date YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="Re-download even if Parquet exists")
    parser.add_argument(
        "--register-only",
        action="store_true",
        help="Only ensure Instrument rows in DB from existing Parquet files (no network calls)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    counts = seed_market_data(
        start_date=date.fromisoformat(args.start),
        force=args.force,
        register_only=args.register_only,
    )
    print(f"Done: {len(counts)} instruments registered, {sum(counts.values())} total bars.")


if __name__ == "__main__":
    main()

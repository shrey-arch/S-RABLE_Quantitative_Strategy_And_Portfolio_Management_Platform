"""Local Parquet-backed market data store.

Stores per-ticker OHLCV bars in ``{market_data_dir}/{SYMBOL}.parquet`` so
backtests, regime classification, scoring, and indicators never query bulk
historical bars over a remote database connection.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pandas as pd

from app.config import settings
from app.enums import Timeframe

PARQUET_COLUMNS = [
    "timestamp",
    "timeframe",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "created_at",
]

# Aliases between Yahoo index symbols and Instrument.symbol names.
_SYMBOL_ALIASES = {
    "^NSEI": "NIFTY50",
    "NSEI": "NIFTY50",
    "^INDIAVIX": "INDIAVIX",
    "^NSEBANK": "BANKNIFTY",
}


@dataclass(frozen=True, slots=True)
class ParquetBar:
    """Lightweight OHLCV record compatible with SQLAlchemy MarketData attributes."""

    instrument_id: UUID
    timestamp: datetime
    timeframe: Timeframe
    open: float
    high: float
    low: float
    close: float
    volume: int
    created_at: datetime


def sanitize_symbol(symbol: str) -> str:
    clean = symbol.strip().upper()
    clean = _SYMBOL_ALIASES.get(clean, clean)
    clean = clean.lstrip("^")
    return re.sub(r"[^A-Z0-9._-]+", "_", clean)


def _to_utc_ts(value: datetime | pd.Timestamp | None) -> pd.Timestamp | None:
    if value is None:
        return None
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.Series(dtype="datetime64[ns, UTC]"),
            "timeframe": pd.Series(dtype="object"),
            "open": pd.Series(dtype="float64"),
            "high": pd.Series(dtype="float64"),
            "low": pd.Series(dtype="float64"),
            "close": pd.Series(dtype="float64"),
            "volume": pd.Series(dtype="int64"),
            "created_at": pd.Series(dtype="datetime64[ns, UTC]"),
        }
    )


class ParquetMarketDataStore:
    """Thread-safe, mtime-cached per-ticker Parquet store."""

    def __init__(self, base_dir: Path | str | None = None):
        self.base_dir = Path(base_dir) if base_dir is not None else Path(settings.market_data_dir)
        self._lock = threading.Lock()
        # path -> ((mtime_ns, size), DataFrame)
        self._cache: dict[Path, tuple[tuple[int, int], pd.DataFrame]] = {}

    def path_for(self, symbol: str) -> Path:
        return self.base_dir / f"{sanitize_symbol(symbol)}.parquet"

    def file_version(self, symbol: str) -> str:
        """O(1) version token for cache keys without loading Parquet contents."""
        path = self.path_for(symbol)
        try:
            stat = path.stat()
            return f"{stat.st_mtime_ns}:{stat.st_size}"
        except FileNotFoundError:
            return "missing"

    def read_frame(self, symbol: str) -> pd.DataFrame:
        path = self.path_for(symbol)
        try:
            stat = path.stat()
        except FileNotFoundError:
            return _empty_frame()

        sig = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            cached = self._cache.get(path)
            if cached is not None and cached[0] == sig:
                return cached[1]

        df = pd.read_parquet(path, engine="pyarrow")
        if df.empty:
            df = _empty_frame()
        else:
            df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
            if "created_at" not in df.columns:
                df["created_at"] = pd.Timestamp.now(tz="UTC")
            else:
                df["created_at"] = pd.to_datetime(df["created_at"], utc=True)
            if "timeframe" not in df.columns:
                df["timeframe"] = Timeframe.ONE_DAY.value
            df = df[PARQUET_COLUMNS].sort_values("timestamp").reset_index(drop=True)

        with self._lock:
            self._cache[path] = (sig, df)
        return df

    def _filtered_frame(
        self,
        *,
        symbol: str,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        timeframe: Timeframe | str | None = None,
    ) -> pd.DataFrame:
        df = self.read_frame(symbol)
        if df.empty:
            return df

        mask = pd.Series(True, index=df.index)
        if timeframe is not None:
            tf_val = timeframe.value if isinstance(timeframe, Timeframe) else str(timeframe)
            mask &= df["timeframe"] == tf_val
        if start_timestamp is not None:
            start_ts = _to_utc_ts(start_timestamp)
            mask &= df["timestamp"] >= start_ts
        if end_timestamp is not None:
            end_ts = _to_utc_ts(end_timestamp)
            mask &= df["timestamp"] <= end_ts

        return df.loc[mask]

    def list_bars(
        self,
        *,
        instrument_id: UUID,
        symbol: str,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        timeframe: Timeframe | str | None = None,
    ) -> list[ParquetBar]:
        filtered = self._filtered_frame(
            symbol=symbol,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            timeframe=timeframe,
        )
        if filtered.empty:
            return []

        return [
            ParquetBar(
                instrument_id=instrument_id,
                timestamp=ts.to_pydatetime(),
                timeframe=Timeframe(tf),
                open=float(o),
                high=float(h),
                low=float(l),
                close=float(c),
                volume=int(v),
                created_at=ca.to_pydatetime(),
            )
            for ts, tf, o, h, l, c, v, ca in zip(
                filtered["timestamp"],
                filtered["timeframe"],
                filtered["open"],
                filtered["high"],
                filtered["low"],
                filtered["close"],
                filtered["volume"],
                filtered["created_at"],
            )
        ]

    def count_bars(
        self,
        *,
        symbol: str,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        timeframe: Timeframe | str | None = None,
    ) -> int:
        filtered = self._filtered_frame(
            symbol=symbol,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            timeframe=timeframe,
        )
        return int(len(filtered))

    def latest_bar(
        self,
        *,
        instrument_id: UUID,
        symbol: str,
        timeframe: Timeframe | str | None = None,
    ) -> ParquetBar | None:
        filtered = self._filtered_frame(symbol=symbol, timeframe=timeframe)
        if filtered.empty:
            return None
        row = filtered.iloc[-1]
        return ParquetBar(
            instrument_id=instrument_id,
            timestamp=row["timestamp"].to_pydatetime(),
            timeframe=Timeframe(row["timeframe"]),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=int(row["volume"]),
            created_at=row["created_at"].to_pydatetime(),
        )

    def write_frame(self, symbol: str, df: pd.DataFrame) -> Path:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        target = self.path_for(symbol)
        out = df[PARQUET_COLUMNS].copy()
        out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True)
        out["created_at"] = pd.to_datetime(out["created_at"], utc=True)
        out["open"] = out["open"].astype("float64")
        out["high"] = out["high"].astype("float64")
        out["low"] = out["low"].astype("float64")
        out["close"] = out["close"].astype("float64")
        out["volume"] = out["volume"].astype("int64")
        out["timeframe"] = out["timeframe"].astype("str")
        out = out.sort_values("timestamp").drop_duplicates(
            subset=["timestamp", "timeframe"], keep="first"
        ).reset_index(drop=True)

        temp_path: Path | None = None
        with self._lock:
            try:
                fd, temp_name = tempfile.mkstemp(
                    prefix=f".{target.stem}.",
                    suffix=".parquet.tmp",
                    dir=self.base_dir,
                )
                os.close(fd)
                temp_path = Path(temp_name)
                out.to_parquet(temp_path, engine="pyarrow", compression="snappy", index=False)
                os.replace(temp_path, target)
            finally:
                if temp_path is not None and temp_path.exists():
                    temp_path.unlink(missing_ok=True)

            stat = target.stat()
            self._cache[target] = ((stat.st_mtime_ns, stat.st_size), out)
        return target

    def upsert_records(self, *, symbol: str, records) -> int:
        """Insert records that do not already exist for (timestamp, timeframe)."""
        if not records:
            return 0

        now_utc = datetime.now(timezone.utc)
        incoming = pd.DataFrame(
            [
                {
                    "timestamp": _to_utc_ts(r.timestamp),
                    "timeframe": r.timeframe.value if isinstance(r.timeframe, Timeframe) else str(r.timeframe),
                    "open": float(r.open),
                    "high": float(r.high),
                    "low": float(r.low),
                    "close": float(r.close),
                    "volume": int(r.volume),
                    "created_at": _to_utc_ts(getattr(r, "created_at", None) or now_utc),
                }
                for r in records
            ],
            columns=PARQUET_COLUMNS,
        )
        incoming = incoming.drop_duplicates(subset=["timestamp", "timeframe"], keep="first")

        existing = self.read_frame(symbol)
        if existing.empty:
            self.write_frame(symbol, incoming)
            return int(len(incoming))

        existing_keys = set(zip(existing["timestamp"], existing["timeframe"]))
        keep_mask = [
            (ts, tf) not in existing_keys
            for ts, tf in zip(incoming["timestamp"], incoming["timeframe"])
        ]
        new_rows = incoming.loc[keep_mask]
        if new_rows.empty:
            return 0

        combined = pd.concat([existing, new_rows], ignore_index=True)
        self.write_frame(symbol, combined)
        return int(len(new_rows))


_default_store: ParquetMarketDataStore | None = None
_store_lock = threading.Lock()


def get_market_data_store() -> ParquetMarketDataStore:
    """Shared process-wide Parquet store matching settings.market_data_dir."""
    global _default_store
    configured = Path(settings.market_data_dir)
    with _store_lock:
        if _default_store is None or _default_store.base_dir != configured:
            _default_store = ParquetMarketDataStore(configured)
        return _default_store

from datetime import datetime
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.data.parquet_store import ParquetMarketDataStore, get_market_data_store
from app.models import Instrument, MarketData


class MarketDataRepository:
    def __init__(self, db: Session, store: ParquetMarketDataStore | None = None):
        self.db = db
        self.store = store or get_market_data_store()

    def _symbol_for(self, instrument_id: UUID) -> str | None:
        instrument = self.db.get(Instrument, instrument_id)
        if instrument is not None and isinstance(instrument.symbol, str) and instrument.symbol:
            return instrument.symbol
        return None

    def data_version(
        self,
        *,
        instrument_id: UUID,
        symbol: str | None = None,
    ) -> str | None:
        """O(1) version token for Parquet-backed market data, or None if not in Parquet."""
        sym = symbol if symbol is not None else self._symbol_for(instrument_id)
        if sym is None:
            return None
        ver = self.store.file_version(sym)
        if ver == "missing":
            return None
        return f"parquet:{sym}:{ver}"

    def create(
        self,
        *,
        instrument_id: UUID,
        timestamp: datetime,
        timeframe,
        open,
        high,
        low,
        close,
        volume: int,
    ):
        symbol = self._symbol_for(instrument_id)
        if symbol is None:
            raise ValueError("Instrument not found.")

        record = SimpleNamespace(
            instrument_id=instrument_id,
            timestamp=timestamp,
            timeframe=timeframe,
            open=float(open),
            high=float(high),
            low=float(low),
            close=float(close),
            volume=int(volume),
        )
        self.store.upsert_records(symbol=symbol, records=[record])
        bars = self.store.list_bars(
            instrument_id=instrument_id,
            symbol=symbol,
            start_timestamp=timestamp,
            end_timestamp=timestamp,
            timeframe=timeframe,
        )
        return bars[-1] if bars else record

    def list(
        self,
        *,
        instrument_id: UUID,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        timeframe=None,
    ) -> list:
        symbol = self._symbol_for(instrument_id)
        if symbol is not None:
            bars = self.store.list_bars(
                instrument_id=instrument_id,
                symbol=symbol,
                start_timestamp=start_timestamp,
                end_timestamp=end_timestamp,
                timeframe=timeframe,
            )
            if bars:
                return bars

        statement = select(MarketData).where(
            MarketData.instrument_id == instrument_id
        )

        if start_timestamp is not None:
            statement = statement.where(
                MarketData.timestamp >= start_timestamp
            )

        if end_timestamp is not None:
            statement = statement.where(
                MarketData.timestamp <= end_timestamp
            )

        if timeframe is not None:
            statement = statement.where(
                MarketData.timeframe == timeframe
            )

        statement = statement.order_by(MarketData.timestamp.asc())

        return list(self.db.scalars(statement).all())

    def get_by_id(
        self,
        *,
        market_data_id: UUID,
    ) -> MarketData | None:
        statement = select(MarketData).where(
            MarketData.id == market_data_id
        )

        return self.db.scalar(statement)

    def insert_ignoring_existing(self, records) -> int:
        """
        Inserts validated records into the instrument's Parquet file; rows that
        already exist for the same timestamp and timeframe are left unchanged.
        Returns how many were inserted.
        """
        if not records:
            return 0

        by_instrument: dict[UUID, list] = {}
        for record in records:
            by_instrument.setdefault(record.instrument_id, []).append(record)

        total_inserted = 0
        for instrument_id, group in by_instrument.items():
            symbol = self._symbol_for(instrument_id)
            if symbol is None:
                continue
            total_inserted += self.store.upsert_records(symbol=symbol, records=group)

        return total_inserted

    def count_for_instrument(self, *, instrument_id: UUID) -> int:
        return self.count_in_range(instrument_id=instrument_id)

    def count_in_range(
        self,
        *,
        instrument_id: UUID,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        timeframe=None,
    ) -> int:
        symbol = self._symbol_for(instrument_id)
        if symbol is not None:
            count = self.store.count_bars(
                symbol=symbol,
                start_timestamp=start_timestamp,
                end_timestamp=end_timestamp,
                timeframe=timeframe,
            )
            if count > 0:
                return count

        statement = select(func.count()).select_from(MarketData).where(
            MarketData.instrument_id == instrument_id
        )
        if timeframe is not None:
            statement = statement.where(MarketData.timeframe == timeframe)
        if start_timestamp is not None:
            statement = statement.where(MarketData.timestamp >= start_timestamp)
        if end_timestamp is not None:
            statement = statement.where(MarketData.timestamp <= end_timestamp)
        return int(self.db.scalar(statement) or 0)

    def latest_bar(self, *, instrument_id: UUID, timeframe=None):
        symbol = self._symbol_for(instrument_id)
        if symbol is not None:
            bar = self.store.latest_bar(
                instrument_id=instrument_id,
                symbol=symbol,
                timeframe=timeframe,
            )
            if bar is not None:
                return bar

        statement = select(MarketData).where(MarketData.instrument_id == instrument_id)
        if timeframe is not None:
            statement = statement.where(MarketData.timeframe == timeframe)
        statement = statement.order_by(MarketData.timestamp.desc()).limit(1)
        return self.db.scalar(statement)

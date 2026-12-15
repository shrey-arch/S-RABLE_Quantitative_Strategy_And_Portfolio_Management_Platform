from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db

router = APIRouter(tags=["Health"])


@router.get("/health")
def health_check(db: Session = Depends(get_db)):
    """Readiness probe for container / Hugging Face Spaces healthchecks."""
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable.",
        ) from exc

    market_dir = Path(settings.market_data_dir)
    parquet_count = len(list(market_dir.glob("*.parquet"))) if market_dir.is_dir() else 0
    return {
        "status": "ok",
        "database": "ok",
        "market_data": "ok" if parquet_count > 0 else "empty",
        "parquet_files": parquet_count,
    }

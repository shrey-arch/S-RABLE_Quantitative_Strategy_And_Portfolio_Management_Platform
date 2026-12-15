from app.db.base import Base
from app.db.database import engine


def init_db() -> None:
    """Create all ORM tables on the configured database if they do not exist."""
    import app.models  # noqa: F401 - register all SQLAlchemy models on Base.metadata

    Base.metadata.create_all(bind=engine)

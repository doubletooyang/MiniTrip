from __future__ import annotations

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import Base

engine = create_engine(
    settings.sqlalchemy_database_url,
    connect_args={"check_same_thread": False, "timeout": 15},
    future=True,
)


@event.listens_for(engine, "connect")
def _configure_sqlite_wal(dbapi_conn, _connection_record) -> None:
    """Enable SQLite WAL mode & busy_timeout so concurrent Web UI, background scheduler,
    and remote MCP requests never collide with `database is locked` errors.
    """
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _schema_needs_v2_reset() -> bool:
    insp = inspect(engine)
    if "trips" not in insp.get_table_names():
        return False
    trip_cols = {c["name"] for c in insp.get_columns("trips")}
    snap_cols = (
        {c["name"] for c in insp.get_columns("price_snapshots")}
        if "price_snapshots" in insp.get_table_names()
        else set()
    )
    return "members" not in trip_cols or "platform_code" not in snap_cols


def _ensure_v4_availability_columns() -> None:
    """Losslessly adds availability-monitoring columns to an existing minitrip.db."""
    insp = inspect(engine)
    if "price_watches" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("price_watches")}
    alter_statements = []
    if "watch_mode" not in cols:
        alter_statements.append("ALTER TABLE price_watches ADD COLUMN watch_mode VARCHAR(20) DEFAULT 'price'")
    if "watch_keyword" not in cols:
        alter_statements.append("ALTER TABLE price_watches ADD COLUMN watch_keyword VARCHAR(240) DEFAULT ''")
    if "trigger_when" not in cols:
        alter_statements.append("ALTER TABLE price_watches ADD COLUMN trigger_when VARCHAR(20) DEFAULT 'disappears'")
    if "is_available" not in cols:
        alter_statements.append("ALTER TABLE price_watches ADD COLUMN is_available BOOLEAN")
    if "last_state_text" not in cols:
        alter_statements.append("ALTER TABLE price_watches ADD COLUMN last_state_text VARCHAR(300)")
    if alter_statements:
        with engine.begin() as conn:
            for stmt in alter_statements:
                conn.execute(text(stmt))


def _ensure_v6_trip_local_currency() -> None:
    """Losslessly adds `local_currency` column to `trips` for unrestricted global 160+ ISO currency support."""
    insp = inspect(engine)
    if "trips" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("trips")}
    if "local_currency" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE trips ADD COLUMN local_currency VARCHAR(10)"))


def init_db() -> None:
    if _schema_needs_v2_reset():
        Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    _ensure_v4_availability_columns()
    _ensure_v6_trip_local_currency()
    settings.resolved_receipts_dir.mkdir(parents=True, exist_ok=True)

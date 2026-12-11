from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import Base

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 7

engine = create_engine(
    settings.sqlalchemy_database_url,
    connect_args={"check_same_thread": False, "timeout": 15},
    future=True,
)

_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_URLS: set[str] = set()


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


def _get_user_version(bind_engine) -> int:
    with bind_engine.connect() as conn:
        val = conn.execute(text("PRAGMA user_version")).scalar()
        return int(val or 0)


def _set_user_version(bind_engine, version: int) -> None:
    with bind_engine.begin() as conn:
        conn.execute(text(f"PRAGMA user_version = {int(version)}"))


def _backup_sqlite_file(bind_engine) -> Path | None:
    """Create a WAL-consistent online SQLite backup via `sqlite3.Connection.backup()`.
    Unlike `shutil.copy2`, this captures all recently committed transactions still residing
    in the `-wal` file into a single self-contained backup file.
    """
    db_path_str = getattr(bind_engine.url, "database", None)
    if not db_path_str or db_path_str == ":memory:":
        return None
    db_file = Path(db_path_str)
    if not db_file.is_file() or db_file.stat().st_size == 0:
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    backup_path = db_file.with_name(f"{db_file.name}.bak.{ts}")
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(db_file), timeout=15.0)
        dst_conn = sqlite3.connect(str(backup_path), timeout=15.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        logger.info("Created WAL-consistent SQLite backup prior to schema migration: %s", backup_path)
        return backup_path
    except Exception as exc:
        logger.warning("Failed to back up SQLite DB before migration: %s", exc)
        if dst_conn is not None:
            try:
                dst_conn.close()
                dst_conn = None
            except Exception:
                pass
        try:
            backup_path.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


def _sql_default_literal(col) -> str | None:
    """Derive a safe constant SQLite DEFAULT clause for a missing column when possible."""
    default = col.default
    if default is None:
        return None

    val = None
    if getattr(default, "is_scalar", False):
        val = default.arg
    elif getattr(default, "is_callable", False):
        try:
            arg_fn = default.arg
            val = arg_fn(None)
        except TypeError:
            try:
                val = default.arg()
            except Exception:
                return None
        except Exception:
            return None
    else:
        return None

    if val is None or isinstance(val, datetime):
        # SQLite `ALTER TABLE ADD COLUMN` does not permit non-constant timestamp defaults;
        # leave nullable so existing rows remain valid without failing ALTER TABLE.
        return None
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (list, dict)):
        encoded = json.dumps(val, ensure_ascii=False).replace("'", "''")
        return f"'{encoded}'"
    if isinstance(val, str):
        escaped = val.replace("'", "''")
        return f"'{escaped}'"
    return None


def _collect_lossless_alter_statements(bind_engine) -> list[str]:
    """Reflect ALL tables and columns from SQLAlchemy `Base.metadata` against the live SQLite
    database and generate lossless `ALTER TABLE ADD COLUMN` statements for EVERY missing column.
    NEVER drops tables or deletes user data.
    """
    insp = inspect(bind_engine)
    existing_tables = set(insp.get_table_names())
    stmts: list[str] = []

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_cols = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing_cols or col.primary_key:
                continue
            sql_type = col.type.compile(dialect=bind_engine.dialect)
            default_lit = _sql_default_literal(col)
            default_clause = f" DEFAULT {default_lit}" if default_lit is not None else ""
            stmts.append(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {sql_type}{default_clause}')

    return stmts


def reset_init_db_cache() -> None:
    with _INIT_LOCK:
        _INITIALIZED_DB_URLS.clear()


def init_db(*, force: bool = False, bind_engine=None) -> None:
    """Idempotent lossless database initializer & `PRAGMA user_version` migrator.
    - Runs once per process per engine URL (unless `force=True`).
    - Automatically creates a WAL-consistent `.bak` copy before applying any `ALTER TABLE`.
    - Reflects ALL SQLAlchemy models so legacy databases missing ANY column are healed cleanly.
    - Never drops existing tables.
    """
    target_engine = bind_engine or engine
    cache_key = f"{id(target_engine)}:{target_engine.url}"
    with _INIT_LOCK:
        if not force and cache_key in _INITIALIZED_DB_URLS:
            return

        current_ver = _get_user_version(target_engine)
        pending_alters = _collect_lossless_alter_statements(target_engine)

        if pending_alters:
            _backup_sqlite_file(target_engine)
            with target_engine.begin() as conn:
                for stmt in pending_alters:
                    conn.execute(text(stmt))

        Base.metadata.create_all(bind=target_engine)

        # Ensure per-trip idempotency index for offline-synced expenses (lossless & idempotent)
        with target_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_expenses_trip_client_sync_id "
                    "ON expenses (trip_id, client_sync_id) WHERE client_sync_id IS NOT NULL"
                )
            )

        if current_ver < CURRENT_SCHEMA_VERSION:
            _set_user_version(target_engine, CURRENT_SCHEMA_VERSION)

        _INITIALIZED_DB_URLS.add(cache_key)

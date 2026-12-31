import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from core.config import settings
from core.logger import get_logger

logger = get_logger("core.database")
_db_lock = threading.RLock()


@contextmanager
def get_connection():
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _db_lock:
        conn = sqlite3.connect(str(settings.DB_PATH), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def prune_downtime_logs(conn: sqlite3.Connection, max_rows: int = 20) -> None:
    conn.execute(
        """
        DELETE FROM downtime_logs
        WHERE id NOT IN (
            SELECT id FROM downtime_logs ORDER BY id DESC LIMIT ?
        )
        """,
        (max_rows,),
    )


def prune_service_logs(conn: sqlite3.Connection, max_rows: int = 600) -> None:
    conn.execute(
        """
        DELETE FROM service_logs
        WHERE id NOT IN (
            SELECT id FROM service_logs ORDER BY id DESC LIMIT ?
        )
        """,
        (max_rows,),
    )


def init_db() -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    initial_mode = settings.VPS_MODE if settings.VPS_MODE in settings.VALID_MODES else "SCHEDULED_10_22"
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vps_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                mode TEXT NOT NULL DEFAULT 'SCHEDULED_10_22',
                status TEXT NOT NULL DEFAULT 'ONLINE',
                last_sync_at TEXT,
                last_sync_ok INTEGER NOT NULL DEFAULT 0,
                last_sync_error TEXT,
                battery_percent INTEGER,
                ac_online INTEGER,
                charging INTEGER,
                conservation_mode INTEGER,
                uptime_seconds INTEGER DEFAULT 0,
                schedule_start_min INTEGER NOT NULL DEFAULT 600,
                schedule_end_min INTEGER NOT NULL DEFAULT 1320,
                updated_at TEXT NOT NULL
            )
            """
        )
        # Idempotent migration for existing core_vps.db files
        existing_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(vps_state)").fetchall()
        }
        if "schedule_start_min" not in existing_cols:
            conn.execute("ALTER TABLE vps_state ADD COLUMN schedule_start_min INTEGER NOT NULL DEFAULT 600")
        if "schedule_end_min" not in existing_cols:
            conn.execute("ALTER TABLE vps_state ADD COLUMN schedule_end_min INTEGER NOT NULL DEFAULT 1320")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS downtime_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT 'UNKNOWN',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sentinel_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                last_active_ts REAL,
                outage_start_ts REAL,
                last_sleep_reason TEXT,
                lid_state TEXT DEFAULT 'UNKNOWN',
                sentinel_started_ts REAL,
                continuous_start_ts REAL,
                state_code TEXT DEFAULT 'ACTIVE',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS services_registry (
                service_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                owner_app TEXT NOT NULL DEFAULT 'custom',
                work_dir TEXT NOT NULL,
                start_command TEXT NOT NULL,
                process_match TEXT NOT NULL DEFAULT '',
                local_port INTEGER,
                health_endpoint TEXT,
                priority_order INTEGER NOT NULL DEFAULT 50,
                schedule_policy TEXT NOT NULL DEFAULT 'FOLLOW_VPS_MODE',
                auto_restart INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                default_enabled INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'STOPPED',
                pid INTEGER,
                last_started_at TEXT,
                last_error TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        svc_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(services_registry)").fetchall()
        }
        if "default_enabled" not in svc_cols:
            conn.execute("ALTER TABLE services_registry ADD COLUMN default_enabled INTEGER NOT NULL DEFAULT 1")
            conn.execute(
                """
                UPDATE services_registry
                SET default_enabled = 0
                WHERE service_id IN ('ponnostack_agent', 'ponnostack_store_agent')
                """
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS service_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                service_id TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'INFO',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_service_logs_sid ON service_logs(service_id, id)"
        )

        conn.execute(
            """
            INSERT OR IGNORE INTO vps_state (id, mode, status, updated_at)
            VALUES (1, ?, 'ONLINE', ?)
            """,
            (initial_mode, now_iso),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO sentinel_meta (id, last_active_ts, outage_start_ts, last_sleep_reason, lid_state, state_code, updated_at)
            VALUES (1, NULL, NULL, NULL, 'UNKNOWN', 'ACTIVE', ?)
            """,
            (now_iso,),
        )
        prune_downtime_logs(conn, max_rows=20)
        prune_service_logs(conn, max_rows=600)

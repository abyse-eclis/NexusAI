import sqlite3
from pathlib import Path

LATEST_SCHEMA_VERSION = 9


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}


def _add_column(db: sqlite3.Connection, table: str, name: str, declaration: str) -> None:
    if name not in _columns(db, table):
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def initialize(path: Path) -> None:
    """Apply additive, restart-safe schema migrations without deleting existing data."""
    with connect(path) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        db.executescript("""
        CREATE TABLE IF NOT EXISTS applications (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS api_keys (
          id TEXT PRIMARY KEY, application_id TEXT, label TEXT NOT NULL,
          prefix TEXT NOT NULL, secret_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL,
          revoked INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          last_used_at TEXT, FOREIGN KEY(application_id) REFERENCES applications(id)
        );
        CREATE TABLE IF NOT EXISTS aliases (
          alias TEXT PRIMARY KEY, provider TEXT NOT NULL, native_model TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY, status TEXT NOT NULL, provider TEXT, model TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, details TEXT
        );
        """)
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=1").fetchone():
            db.execute("INSERT INTO schema_migrations(version) VALUES(1)")
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=2").fetchone():
            _add_column(db, "applications", "priority", "INTEGER NOT NULL DEFAULT 0")
            _add_column(db, "applications", "requests_per_minute", "INTEGER NOT NULL DEFAULT 60")
            _add_column(db, "applications", "concurrency_limit", "INTEGER NOT NULL DEFAULT 1")
            _add_column(db, "api_keys", "expires_at", "TEXT")
            _add_column(db, "api_keys", "requests_per_minute", "INTEGER NOT NULL DEFAULT 60")
            _add_column(db, "api_keys", "concurrency_limit", "INTEGER NOT NULL DEFAULT 1")
            _add_column(db, "api_keys", "idempotency_namespace", "TEXT")
            for name, declaration in {
                "application_id": "TEXT REFERENCES applications(id)",
                "priority": "INTEGER NOT NULL DEFAULT 0",
                "job_type": "TEXT NOT NULL DEFAULT 'chat'",
                "idempotency_key": "TEXT",
                "progress": "REAL",
                "started_at": "TEXT",
                "completed_at": "TEXT",
                "error_code": "TEXT",
                "retry_count": "INTEGER NOT NULL DEFAULT 0",
                "result_metadata": "TEXT",
            }.items():
                _add_column(db, "jobs", name, declaration)
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency ON jobs(application_id,idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority ON jobs(status,priority DESC,created_at)"
            )
            db.execute("INSERT INTO schema_migrations(version) VALUES(2)")
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=3").fetchone():
            db.executescript("""
            CREATE TABLE IF NOT EXISTS benchmark_runs (
              id TEXT PRIMARY KEY, model TEXT NOT NULL, provider TEXT NOT NULL,
              status TEXT NOT NULL, configuration TEXT NOT NULL DEFAULT '{}',
              metrics TEXT NOT NULL DEFAULT '{}', error_code TEXT,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS api_usage (
              id INTEGER PRIMARY KEY AUTOINCREMENT, key_id TEXT, application_id TEXT,
              model TEXT, status_code INTEGER NOT NULL,
              latency_ms REAL, prompt_tokens INTEGER, completion_tokens INTEGER,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              FOREIGN KEY(key_id) REFERENCES api_keys(id),
              FOREIGN KEY(application_id) REFERENCES applications(id)
            );
            CREATE INDEX IF NOT EXISTS idx_api_usage_created ON api_usage(created_at);
            """)
            db.execute("INSERT INTO schema_migrations(version) VALUES(3)")
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=4").fetchone():
            db.executescript("""
            CREATE TABLE IF NOT EXISTS web_sessions (
              token_hash TEXT PRIMARY KEY, scopes TEXT NOT NULL,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              expires_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_web_sessions_expires ON web_sessions(expires_at);
            """)
            db.execute("INSERT INTO schema_migrations(version) VALUES(4)")
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
            db.executescript("""
            CREATE TABLE IF NOT EXISTS app_settings (
              key TEXT PRIMARY KEY, value TEXT NOT NULL,
              updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """)
            db.execute("INSERT INTO schema_migrations(version) VALUES(5)")
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=6").fetchone():
            _add_column(db, "jobs", "owner_key_id", "TEXT REFERENCES api_keys(id)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_application_created ON jobs(application_id,created_at DESC)"
            )
            db.execute("INSERT INTO schema_migrations(version) VALUES(6)")
        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=7").fetchone():
            db.executescript("""
            CREATE TABLE IF NOT EXISTS generated_assets (
              id TEXT PRIMARY KEY, application_id TEXT, job_id TEXT, model TEXT NOT NULL,
              relative_path TEXT NOT NULL UNIQUE, mime_type TEXT NOT NULL,
              width INTEGER NOT NULL, height INTEGER NOT NULL, size_bytes INTEGER NOT NULL,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_assets_application_created ON generated_assets(application_id,created_at DESC);
            """)
            db.execute("INSERT INTO schema_migrations(version) VALUES(7)")

        if not db.execute("SELECT 1 FROM schema_migrations WHERE version=8").fetchone():
            _add_column(db, "jobs", "provider_reference", "TEXT")
            _add_column(db, "jobs", "provider_endpoint", "TEXT")
            _add_column(db, "jobs", "provider_unconfirmed", "INTEGER NOT NULL DEFAULT 0")
            _add_column(db, "jobs", "cancel_requested", "INTEGER NOT NULL DEFAULT 0")
            _add_column(db, "generated_assets", "provider", "TEXT")
            _add_column(db, "generated_assets", "provider_reference", "TEXT")
            db.execute("UPDATE jobs SET job_type='text_inference' WHERE job_type='chat'")
            db.execute("INSERT INTO schema_migrations(version) VALUES(8)")

        db.execute("""
            CREATE TABLE IF NOT EXISTS image_fence_recoveries (
                job_id TEXT PRIMARY KEY, provider_reference TEXT, provider_endpoint TEXT,
                actor_id TEXT NOT NULL, evidence TEXT NOT NULL,
                recovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES(9)")

import sqlite3

from nexusai.storage.database import LATEST_SCHEMA_VERSION, connect, initialize


def test_sqlite_wal_and_migrations_are_repeatable(tmp_path):
    path = tmp_path / "state" / "nexusai.sqlite3"
    initialize(path)
    with connect(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        versions = [
            row[0] for row in db.execute("SELECT version FROM schema_migrations ORDER BY version")
        ]
        assert versions == list(range(1, LATEST_SCHEMA_VERSION + 1))
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    initialize(path)
    with connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT count(*) FROM applications").fetchone()[0] == 0
    assert {
        "applications",
        "api_keys",
        "aliases",
        "jobs",
        "benchmark_runs",
        "web_sessions",
        "app_settings",
    } <= names


def test_migrations_preserve_existing_rows(tmp_path):
    path = tmp_path / "existing.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("""
      CREATE TABLE applications(id TEXT PRIMARY KEY,name TEXT NOT NULL,description TEXT NOT NULL DEFAULT '',enabled INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
      CREATE TABLE api_keys(id TEXT PRIMARY KEY,application_id TEXT,label TEXT NOT NULL,prefix TEXT NOT NULL,secret_hash TEXT NOT NULL UNIQUE,scopes TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,last_used_at TEXT,FOREIGN KEY(application_id) REFERENCES applications(id));
      CREATE TABLE aliases(alias TEXT PRIMARY KEY,provider TEXT NOT NULL,native_model TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
      CREATE TABLE jobs(id TEXT PRIMARY KEY,status TEXT NOT NULL,provider TEXT,model TEXT,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,details TEXT);
      INSERT INTO applications(id,name) VALUES('app_existing','existing');
      INSERT INTO aliases(alias,provider,native_model) VALUES('local-fast','ollama','qwen3:1.7b');
    """)
    db.commit()
    db.close()
    initialize(path)
    with connect(path) as db:
        assert (
            db.execute("SELECT name FROM applications WHERE id='app_existing'").fetchone()[0]
            == "existing"
        )
        assert (
            db.execute("SELECT native_model FROM aliases WHERE alias='local-fast'").fetchone()[0]
            == "qwen3:1.7b"
        )
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_v7_assets_and_text_jobs_survive_image_migration(tmp_path):
    path = tmp_path / "v7.sqlite3"
    initialize(path)
    with connect(path) as db:
        for table, names in {
            "jobs": ("provider_reference", "provider_endpoint", "provider_unconfirmed", "cancel_requested"),
            "generated_assets": ("provider", "provider_reference"),
        }.items():
            for name in names:
                db.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
        db.execute("DELETE FROM schema_migrations WHERE version=8")
        db.execute("INSERT INTO jobs(id,status,job_type) VALUES('old','Completed','chat')")
        db.execute("""
            INSERT INTO generated_assets(id,model,relative_path,mime_type,width,height,size_bytes)
            VALUES('existing','model','existing.png','image/png',64,64,1)
        """)
    initialize(path)
    initialize(path)
    with connect(path) as db:
        job = db.execute("SELECT * FROM jobs WHERE id='old'").fetchone()
        asset = db.execute("SELECT * FROM generated_assets WHERE id='existing'").fetchone()
        assert job["job_type"] == "text_inference" and job["status"] == "Completed"
        assert job["provider_reference"] is None and job["provider_unconfirmed"] == 0
        assert asset["relative_path"] == "existing.png" and asset["provider"] is None


def test_v8_pending_fence_survives_recovery_audit_migration(tmp_path):
    path = tmp_path / "v8.sqlite3"
    initialize(path)
    with connect(path) as db:
        db.execute("DROP TABLE image_fence_recoveries")
        db.execute("DELETE FROM schema_migrations WHERE version=9")
        db.execute("""
            INSERT INTO jobs(id,status,job_type,provider_reference,provider_endpoint,provider_unconfirmed)
            VALUES('old','Interrupted','image_generation','comfy-ref','http://127.0.0.1:8188',1)
        """)
    initialize(path)
    initialize(path)
    with connect(path) as db:
        assert db.execute("SELECT provider_unconfirmed FROM jobs WHERE id='old'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM image_fence_recoveries").fetchone()[0] == 0
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

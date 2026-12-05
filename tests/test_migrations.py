"""Миграции применяются к пустой базе (чек-лист p4, пункт 6)."""
import os
import subprocess
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def test_migrations_on_empty_db(tmp_path):
    db = tmp_path / "fresh.db"
    env = {**os.environ, "VERDICT_DB": f"sqlite:///{db}"}

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        capture_output=True, text=True, env=env, cwd=REPO,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert db.exists()

    with sqlite3.connect(db) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        seeded = conn.execute("SELECT COUNT(*) FROM organizations").fetchone()[0]

    assert {"organizations", "reports", "report_transitions",
            "idempotency_keys", "findings", "alembic_version"} <= tables
    assert seeded == 5  # справочник организаций приходит миграцией

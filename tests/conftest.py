"""Shared pytest fixtures."""

import os
import tempfile

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

# Force test config before importing app
os.environ.setdefault("FLASK_ENV", "development")
os.environ.setdefault("SECRET_KEY", "test-secret-key")


@event.listens_for(Engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
    """Enforce SQLite foreign key constraints in tests to mirror PostgreSQL."""
    if dbapi_connection.__class__.__module__.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest.fixture
def app(monkeypatch, tmp_path):
    """Flask app bound to a fresh on-disk SQLite DB per test."""
    db_fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(db_fd)
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"

    import app.backup as _backup
    monkeypatch.setattr(_backup, "SNAPSHOT_DIR", tmp_path / "backups")

    from app import create_app, db as _db

    application = create_app()
    application.config["TESTING"] = True
    application.config["WTF_CSRF_ENABLED"] = False

    with application.app_context():
        # init_db.init_database() already ran in create_app(); start clean.
        _db.session.remove()
        _db.drop_all()
        _db.create_all()
        yield application
        _db.session.remove()

    os.unlink(db_path)


@pytest.fixture
def db(app):
    """SQLAlchemy db bound to the test app."""
    from app import db as _db
    return _db

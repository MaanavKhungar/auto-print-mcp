"""Persistent reservations: commit before calling a print backend, never auto-resubmit."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from .errors import PrintError
from .models import TrackedJob


def default_data_dir():
    configured = os.environ.get("MCP_PRINTER_DATA_DIR")
    return Path(configured).expanduser().resolve() if configured else Path(__file__).resolve().parents[1] / "data"


def now():
    return datetime.now(timezone.utc).isoformat()


class JobStore:
    def __init__(self, data_dir=None):
        self.data_dir = Path(data_dir or default_data_dir()).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.spool_dir = self.data_dir / "spool"
        self.spool_dir.mkdir(exist_ok=True, mode=0o700)
        self.db_path = self.data_dir / "jobs.sqlite3"
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL, printer_id TEXT NOT NULL,
                document_path TEXT NOT NULL, spool_path TEXT NOT NULL,
                document_sha256 TEXT NOT NULL, pages INTEGER NOT NULL,
                state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                native_job_id TEXT, error_code TEXT, error_message TEXT, status_detail TEXT
            )""")
        self.db_path.chmod(0o600)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _job(row):
        return TrackedJob(**dict(row)) if row else None

    def by_request(self, request_id):
        with self._connect() as db:
            return self._job(db.execute("SELECT * FROM jobs WHERE request_id=?", (request_id,)).fetchone())

    def get(self, job_id):
        with self._connect() as db:
            job = self._job(db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())
        if job is None:
            raise PrintError("job_not_found", "No service-owned job has this ID.")
        return job

    def reserve(self, job):
        fields = {k: v for k, v in job.__dict__.items() if k != "replayed"}
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = self._job(db.execute("SELECT * FROM jobs WHERE request_id=?", (job.request_id,)).fetchone())
            if existing:
                if existing.fingerprint != job.fingerprint:
                    raise PrintError("request_conflict", "This request ID was already used for different PDF contents or printer selection.")
                return existing, False
            db.execute("INSERT INTO jobs (" + ",".join(fields) + ") VALUES (" + ",".join("?" for _ in fields) + ")", tuple(fields.values()))
        return job, True

    def update(self, job_id, **changes):
        allowed = {"state", "native_job_id", "error_code", "error_message", "status_detail"}
        if not changes or not set(changes).issubset(allowed):
            raise ValueError("Unsupported job update")
        changes["updated_at"] = now()
        with self._connect() as db:
            db.execute("UPDATE jobs SET " + ",".join(k + "=?" for k in changes) + " WHERE job_id=?", (*changes.values(), job_id))
        return self.get(job_id)

    def list(self, limit=20):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise PrintError("invalid_limit", "Limit must be an integer from 1 to 100.")
        with self._connect() as db:
            return [self._job(r) for r in db.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))]

"""Private per-call records and approved text."""
import sqlite3
from contextlib import contextmanager

from .config import STATE

STATE = STATE / "drafts"


@contextmanager
def database(directory=STATE):
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise PermissionError("Draft directory must be private")
    db = sqlite3.connect(directory / "drafts.sqlite", timeout=5)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS drafts (
                    id INTEGER PRIMARY KEY, provider_id TEXT NOT NULL UNIQUE,
                    direction TEXT NOT NULL, status TEXT NOT NULL,
                    transcript TEXT, draft TEXT, thread_id TEXT, result TEXT
                )
            """)
            yield db
    finally:
        db.close()


def claim(provider_id, direction):
    with database() as db:
        row = db.execute(
            "INSERT OR IGNORE INTO drafts(provider_id, direction, status) VALUES (?, ?, 'listening')",
            (provider_id, direction),
        )
        return row.lastrowid if row.rowcount else None


def finish(draft_id, status, transcript=None):
    with database() as db:
        db.execute("""
            UPDATE drafts SET status = ?, transcript = ?,
                draft = CASE WHEN ? = 'pending' THEN ? ELSE NULL END
            WHERE id = ? AND status = 'listening'
        """, (status, transcript, status, transcript, draft_id))


def get(draft_id=None):
    query = "SELECT id AS draft_id, direction, status, transcript, draft, thread_id, result FROM drafts"
    with database() as db:
        if draft_id is None:
            row = db.execute(query + " ORDER BY id DESC LIMIT 1").fetchone()
        else:
            row = db.execute(query + " WHERE id = ?", (draft_id,)).fetchone()
        return dict(row) if row else {"status": "no_draft"}


def approve(draft_id, edited_instructions):
    with database() as db:
        row = db.execute("SELECT draft FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if row is None:
            return False
        draft = (row["draft"] or "") if edited_instructions is None else edited_instructions.strip()
        if not 1 <= len(draft) <= 4000:
            raise ValueError("Provide between 1 and 4,000 characters of instructions.")
        cursor = db.execute("""
            UPDATE drafts SET status = 'approved', draft = ?
            WHERE id = ? AND status = 'pending'
        """, (draft, draft_id))
        return cursor.rowcount == 1


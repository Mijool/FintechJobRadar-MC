"""
storage.py - Local SQLite persistence for Saved/Applied status, Journal notes,
and safe per-source expiration tracking.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time

from .sources import RawJob

VALID_STATUSES = {"none", "saved", "applied"}


@dataclass(slots=True)
class JobStateRecord:
    """User tracking state merged into every MatchedJob before display."""
    job_id: str
    status: str = "none"
    status_updated_at: float | None = None
    journal_note: str = ""
    is_expired: bool = False


class JobStorage:
    """Short-lived WAL SQLite wrapper storing job states in `job_radar.db`."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_state (
                    job_id TEXT PRIMARY KEY,
                    source_key TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'none',
                    status_updated_at REAL,
                    journal_note TEXT NOT NULL DEFAULT '',
                    is_expired INTEGER NOT NULL DEFAULT 0,
                    first_seen_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    snapshot_json TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_job_state_source ON job_state(source_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_job_state_status ON job_state(status)")

    def sync_fetched_jobs(self, jobs: list[RawJob], succeeded_source_keys: set[str]) -> None:
        """
        Save latest posting snapshots and mark jobs expired ONLY if their exact
        `source_key` succeeded cleanly in this batch and omitted them.
        """
        now = time.time()
        live_by_source: dict[str, set[str]] = {k: set() for k in succeeded_source_keys}

        with self._connect() as conn:
            for job in jobs:
                snap = json.dumps(job.to_dict(), ensure_ascii=False)
                if job.source_key in live_by_source:
                    live_by_source[job.source_key].add(job.job_id)

                conn.execute(
                    """
                    INSERT INTO job_state (
                        job_id, source_key, status, status_updated_at, journal_note,
                        is_expired, first_seen_at, last_seen_at, snapshot_json
                    )
                    VALUES (?, ?, 'none', NULL, '', 0, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        source_key = excluded.source_key,
                        is_expired = 0,
                        last_seen_at = excluded.last_seen_at,
                        snapshot_json = excluded.snapshot_json
                    """,
                    (job.job_id, job.source_key, now, now, snap),
                )

            for source_key, live_ids in live_by_source.items():
                if live_ids:
                    placeholders = ",".join("?" for _ in live_ids)
                    conn.execute(
                        f"UPDATE job_state SET is_expired = 1 WHERE source_key = ? AND job_id NOT IN ({placeholders})",
                        (source_key, *live_ids),
                    )
                else:
                    conn.execute("UPDATE job_state SET is_expired = 1 WHERE source_key = ?", (source_key,))

            # Prune expired rows that have no user status or journal note
            conn.execute(
                "DELETE FROM job_state WHERE is_expired = 1 AND status = 'none' AND TRIM(journal_note) = ''"
            )

    def get_states_map(self) -> dict[str, JobStateRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id, status, status_updated_at, journal_note, is_expired FROM job_state"
            ).fetchall()
        return {
            r["job_id"]: JobStateRecord(
                job_id=r["job_id"],
                status=r["status"],
                status_updated_at=r["status_updated_at"],
                journal_note=r["journal_note"] or "",
                is_expired=bool(r["is_expired"]),
            )
            for r in rows
        }

    def get_tracked_jobs(self) -> list[RawJob]:
        """Load cached snapshots for all Saved, Applied, or Noted jobs (including expired ones)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT snapshot_json FROM job_state
                WHERE status IN ('saved', 'applied') OR TRIM(journal_note) != ''
                """
            ).fetchall()
        out: list[RawJob] = []
        for r in rows:
            try:
                out.append(RawJob.from_dict(json.loads(r["snapshot_json"])))
            except (ValueError, TypeError):
                continue
        return out

    def count_tracked(self) -> dict[str, int]:
        """Return counts of Saved, Applied, and total tracked (including noted) jobs."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM job_state WHERE status IN ('saved', 'applied') GROUP BY status"
            ).fetchall()
            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM job_state WHERE status IN ('saved', 'applied') OR TRIM(journal_note) != ''"
            ).fetchone()
        counts = {"saved": 0, "applied": 0, "total": int(total_row["cnt"]) if total_row else 0}
        for r in rows:
            counts[r["status"]] = int(r["cnt"])
        return counts

    def update_status(self, job_id: str, status: str) -> JobStateRecord | None:
        norm = status.strip().lower()
        if norm not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'.")
        updated_at = time.time() if norm != "none" else None

        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE job_state SET status = ?, status_updated_at = ? WHERE job_id = ?",
                (norm, updated_at, job_id),
            )
            if cur.rowcount == 0:
                return None
            r = conn.execute(
                "SELECT job_id, status, status_updated_at, journal_note, is_expired FROM job_state WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return JobStateRecord(r["job_id"], r["status"], r["status_updated_at"], r["journal_note"] or "", bool(r["is_expired"]))

    def update_journal(self, job_id: str, journal_note: str) -> JobStateRecord | None:
        cleaned = journal_note.strip()
        with self._connect() as conn:
            cur = conn.execute("UPDATE job_state SET journal_note = ? WHERE job_id = ?", (cleaned, job_id))
            if cur.rowcount == 0:
                return None
            r = conn.execute(
                "SELECT job_id, status, status_updated_at, journal_note, is_expired FROM job_state WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return JobStateRecord(r["job_id"], r["status"], r["status_updated_at"], r["journal_note"] or "", bool(r["is_expired"]))

    def get_tracked_entries(self) -> list[dict]:
        """
        Return full tracked records (Saved, Applied, or containing a Note) joined with
        their cached RawJob snapshot, newest activity first, for the Saved Jobs modal.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT job_id,
                       status,
                       status_updated_at,
                       journal_note,
                       is_expired,
                       last_seen_at,
                       snapshot_json
                FROM job_state
                WHERE status IN ('saved', 'applied')
                   OR TRIM(journal_note) != ''
                ORDER BY COALESCE (status_updated_at, last_seen_at) DESC
                """
            ).fetchall()

        entries: list[dict] = []
        for r in rows:
            try:
                snapshot = json.loads(r["snapshot_json"])
            except (ValueError, TypeError):
                continue
            entries.append(
                {
                    "job_id": r["job_id"],
                    "status": r["status"],
                    "status_updated_at": r["status_updated_at"],
                    "journal_note": r["journal_note"] or "",
                    "is_expired": bool(r["is_expired"]),
                    "last_seen_at": r["last_seen_at"],
                    "snapshot": snapshot,
                }
            )
        return entries
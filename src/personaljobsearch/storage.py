"""
storage.py - Local SQLite persistence for application tracking, journal notes,
and safe expiration detection.

Database location: `<project_root>/job_radar.db` (ignored by Git via `.gitignore`).

Table `job_state`:
- job_id            TEXT PRIMARY KEY  Deterministic 16-char hash from `sources.make_job_id`
- source_key        TEXT              Feed key (e.g. `greenhouse:chicagotrading`) for safe expiry
- status            TEXT              'none' | 'saved' | 'applied'
- status_updated_at REAL              UTC epoch seconds when status last changed
- journal_note      TEXT              User's free-form personal notes for this listing
- is_expired        INTEGER           1 if missing from a successful fresh fetch of its source_key
- first_seen_at     REAL              UTC epoch seconds when first ingested
- last_seen_at      REAL              UTC epoch seconds when last confirmed live
- snapshot_json     TEXT              JSON-serialized RawJob so expired Saved/Applied cards render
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
    """Persisted user tracking state merged into each MatchedJob before rendering."""
    job_id: str
    status: str = "none"
    status_updated_at: float | None = None
    journal_note: str = ""
    is_expired: bool = False


class JobStorage:
    """Thin, thread-safe SQLite wrapper (opens short-lived WAL connections per call)."""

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
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_job_state_source ON job_state(source_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_job_state_status ON job_state(status)"
            )

    def sync_fetched_jobs(
        self,
        jobs: list[RawJob],
        succeeded_source_keys: set[str],
    ) -> None:
        """
        Persist fresh job snapshots and safely mark missing jobs as expired.

        Expiration rule:
        Only rows belonging to a `source_key` in `succeeded_source_keys` that were NOT
        returned in this batch are marked `is_expired = 1`. Failed or skipped feeds
        never trigger false expirations.
        """
        now = time.time()
        live_ids_by_source: dict[str, set[str]] = {k: set() for k in succeeded_source_keys}

        with self._connect() as conn:
            for job in jobs:
                snapshot = json.dumps(job.to_dict(), ensure_ascii=False)
                if job.source_key in live_ids_by_source:
                    live_ids_by_source[job.source_key].add(job.job_id)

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
                    (job.job_id, job.source_key, now, now, snapshot),
                )

            # Mark previously seen jobs from each SUCCEEDED source as expired if absent now
            for source_key, live_ids in live_ids_by_source.items():
                if live_ids:
                    placeholders = ",".join("?" for _ in live_ids)
                    conn.execute(
                        f"""
                        UPDATE job_state
                        SET is_expired = 1
                        WHERE source_key = ?
                          AND job_id NOT IN ({placeholders})
                        """,
                        (source_key, *live_ids),
                    )
                else:
                    conn.execute(
                        "UPDATE job_state SET is_expired = 1 WHERE source_key = ?",
                        (source_key,),
                    )

            # Keep database tidy: remove expired rows that have no status and no journal note
            conn.execute(
                """
                DELETE FROM job_state
                WHERE is_expired = 1 AND status = 'none' AND TRIM(journal_note) = ''
                """
            )

    def get_states_map(self) -> dict[str, JobStateRecord]:
        """Return `{job_id: JobStateRecord}` for all persisted jobs."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id, status, status_updated_at, journal_note, is_expired FROM job_state"
            ).fetchall()

        return {
            row["job_id"]: JobStateRecord(
                job_id=row["job_id"],
                status=row["status"],
                status_updated_at=row["status_updated_at"],
                journal_note=row["journal_note"] or "",
                is_expired=bool(row["is_expired"]),
            )
            for row in rows
        }

    def get_tracked_expired_jobs(self) -> list[RawJob]:
        """
        Return cached `RawJob` snapshots for expired jobs that the user Saved, Applied to,
        or attached a Journal note to so their history remains visible in the UI.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT snapshot_json FROM job_state
                WHERE is_expired = 1
                  AND (status IN ('saved', 'applied') OR TRIM(journal_note) != '')
                """
            ).fetchall()

        restored: list[RawJob] = []
        for row in rows:
            try:
                restored.append(RawJob.from_dict(json.loads(row["snapshot_json"])))
            except (ValueError, TypeError):
                continue
        return restored

    def update_status(self, job_id: str, status: str) -> JobStateRecord | None:
        """Set a job's status (`none`, `saved`, `applied`) and refresh `status_updated_at`."""
        norm = status.strip().lower()
        if norm not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Expected one of {sorted(VALID_STATUSES)}.")

        updated_at = time.time() if norm != "none" else None
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE job_state
                SET status = ?, status_updated_at = ?
                WHERE job_id = ?
                """,
                (norm, updated_at, job_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT job_id, status, status_updated_at, journal_note, is_expired "
                "FROM job_state WHERE job_id = ?",
                (job_id,),
            ).fetchone()

        return JobStateRecord(
            job_id=row["job_id"],
            status=row["status"],
            status_updated_at=row["status_updated_at"],
            journal_note=row["journal_note"] or "",
            is_expired=bool(row["is_expired"]),
        )

    def update_journal(self, job_id: str, journal_note: str) -> JobStateRecord | None:
        """Save or clear the personal journal note for a job."""
        cleaned = journal_note.strip()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE job_state SET journal_note = ? WHERE job_id = ?",
                (cleaned, job_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT job_id, status, status_updated_at, journal_note, is_expired "
                "FROM job_state WHERE job_id = ?",
                (job_id,),
            ).fetchone()

        return JobStateRecord(
            job_id=row["job_id"],
            status=row["status"],
            status_updated_at=row["status_updated_at"],
            journal_note=row["journal_note"] or "",
            is_expired=bool(row["is_expired"]),
        )
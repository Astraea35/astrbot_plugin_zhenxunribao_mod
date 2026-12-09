from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


DELIVERY_STATUSES = {"submitted", "failed", "unknown", "skipped"}
BLOCKING_STATUSES = {"submitted", "unknown"}


class DeliveryStore:
    """Small cross-process delivery ledger for the scheduled report."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    plan_date TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    scheduled_for TEXT,
                    trigger TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    summary TEXT
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    plan_date TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    target_key TEXT NOT NULL,
                    target_label TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    attempted_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS deliveries_target_date
                    ON deliveries (plan_date, timezone, target_key, id);
                CREATE INDEX IF NOT EXISTS deliveries_target_key
                    ON deliveries (target_key, id DESC);
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('target_salt', ?)",
                (secrets.token_hex(32),),
            )
            row = connection.execute(
                "SELECT value FROM meta WHERE key = 'target_salt'"
            ).fetchone()
            self._target_salt = bytes.fromhex(str(row["value"]))
        finally:
            connection.close()

    @staticmethod
    def _timestamp() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S%z")

    def target_key(self, target: str) -> str:
        return hmac.new(
            self._target_salt,
            str(target).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def begin_run(
        self,
        *,
        plan_date: str,
        timezone: str,
        scheduled_for: str | None,
        trigger: str = "scheduled",
    ) -> str:
        run_id = uuid.uuid4().hex
        now = self._timestamp()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, plan_date, timezone, scheduled_for, trigger,
                    started_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'running')
                """,
                (run_id, plan_date, timezone, scheduled_for, trigger, now),
            )
        return run_id

    def reserve_delivery(
        self,
        *,
        run_id: str,
        plan_date: str,
        timezone: str,
        target: str,
        target_label: str,
        platform: str,
    ) -> dict:
        """Reserve a send before network I/O.

        The initial ``unknown`` row is intentional: if the process stops after
        the adapter accepts the message but before the result is recorded, the
        next scheduler instance must not send the same target again that day.
        """

        key = self.target_key(target)
        now = self._timestamp()
        with self._transaction() as connection:
            previous = connection.execute(
                """
                SELECT status FROM deliveries
                WHERE plan_date = ? AND timezone = ? AND target_key = ?
                  AND status IN ('submitted', 'unknown')
                ORDER BY id DESC LIMIT 1
                """,
                (plan_date, timezone, key),
            ).fetchone()
            if previous is not None:
                status = str(previous["status"])
                reason = (
                    "同日同目标已确认提交"
                    if status == "submitted"
                    else "同日同目标发送结果未知，禁止重发"
                )
                cursor = connection.execute(
                    """
                    INSERT INTO deliveries (
                        run_id, plan_date, timezone, target_key, target_label,
                        platform, status, reason, attempted_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'skipped', ?, ?, ?)
                    """,
                    (
                        run_id,
                        plan_date,
                        timezone,
                        key,
                        target_label,
                        platform,
                        reason,
                        now,
                        now,
                    ),
                )
                return {
                    "action": "skip",
                    "delivery_id": cursor.lastrowid,
                    "previous_status": status,
                    "reason": reason,
                }

            cursor = connection.execute(
                """
                INSERT INTO deliveries (
                    run_id, plan_date, timezone, target_key, target_label,
                    platform, status, reason, attempted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'unknown', ?, ?, ?)
                """,
                (
                    run_id,
                    plan_date,
                    timezone,
                    key,
                    target_label,
                    platform,
                    "发送结果尚未确认",
                    now,
                    now,
                ),
            )
            return {
                "action": "send",
                "delivery_id": cursor.lastrowid,
                "target_key": key,
            }

    def set_delivery(
        self,
        delivery_id: int,
        status: str,
        reason: str | None = None,
    ) -> None:
        if status not in DELIVERY_STATUSES:
            raise ValueError(f"Unsupported delivery status: {status}")
        with self._transaction() as connection:
            connection.execute(
                """
                UPDATE deliveries
                SET status = ?, reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, reason, self._timestamp(), int(delivery_id)),
            )

    def finish_run(self, run_id: str, status: str, summary: str | None = None) -> None:
        with self._transaction() as connection:
            connection.execute(
                """
                UPDATE runs
                SET finished_at = ?, status = ?, summary = ?
                WHERE run_id = ?
                """,
                (self._timestamp(), status, summary, run_id),
            )

    def latest_for_target(self, timezone: str, target: str) -> dict | None:
        key = self.target_key(target)
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT target_label, platform, status, reason, attempted_at,
                       updated_at, plan_date
                FROM deliveries
                WHERE timezone = ? AND target_key = ?
                ORDER BY id DESC LIMIT 1
                """,
                (timezone, key),
            ).fetchone()
            return dict(row) if row else None
        finally:
            connection.close()

    def recent_history(self, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT d.target_label, d.platform, d.status, d.reason,
                       d.plan_date, d.attempted_at, d.updated_at,
                       r.trigger, r.scheduled_for, r.status AS run_status
                FROM deliveries AS d
                LEFT JOIN runs AS r ON r.run_id = d.run_id
                ORDER BY d.id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def cleanup(self, delivery_limit: int = 300, run_limit: int = 120) -> None:
        with self._transaction() as connection:
            connection.execute(
                """
                DELETE FROM deliveries
                WHERE id NOT IN (
                    SELECT id FROM deliveries ORDER BY id DESC LIMIT ?
                )
                """,
                (max(1, int(delivery_limit)),),
            )
            connection.execute(
                """
                DELETE FROM runs
                WHERE run_id NOT IN (
                    SELECT run_id FROM runs ORDER BY started_at DESC LIMIT ?
                )
                """,
                (max(1, int(run_limit)),),
            )

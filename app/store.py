from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def fingerprint(text: str) -> str:
    normalized = " ".join(text.lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class StateStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._migrate()

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")

    def _migrate(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS contexts (
            scope TEXT NOT NULL,
            context_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            payload TEXT NOT NULL,
            delivered_at TEXT,
            stored_at TEXT NOT NULL,
            PRIMARY KEY (scope, context_id)
        );
        CREATE TABLE IF NOT EXISTS conversations (
            conversation_id TEXT PRIMARY KEY,
            merchant_id TEXT,
            customer_id TEXT,
            trigger_id TEXT,
            objective TEXT,
            state TEXT NOT NULL DEFAULT 'proposal',
            last_outbound TEXT,
            ended INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            merchant_id TEXT,
            role TEXT NOT NULL,
            body TEXT NOT NULL,
            body_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_turns_merchant_time
            ON turns(merchant_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_turns_hash
            ON turns(merchant_id, role, body_hash);
        CREATE TABLE IF NOT EXISTS suppressions (
            suppression_key TEXT PRIMARY KEY,
            merchant_id TEXT,
            customer_id TEXT,
            reason TEXT NOT NULL,
            expires_at TEXT,
            created_at TEXT NOT NULL
        );
        """
        with self._lock:
            self._conn.executescript(schema)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def put_context(
        self,
        scope: str,
        context_id: str,
        version: int,
        payload: dict[str, Any],
        delivered_at: str | None,
    ) -> tuple[bool, int | None, str]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT version FROM contexts WHERE scope=? AND context_id=?",
                    (scope, context_id),
                ).fetchone()
                if row and int(row["version"]) >= version:
                    self._conn.execute("ROLLBACK")
                    return False, int(row["version"]), iso_now()
                stored_at = iso_now()
                self._conn.execute(
                    """
                    INSERT INTO contexts(scope, context_id, version, payload, delivered_at, stored_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scope, context_id) DO UPDATE SET
                        version=excluded.version,
                        payload=excluded.payload,
                        delivered_at=excluded.delivered_at,
                        stored_at=excluded.stored_at
                    """,
                    (scope, context_id, version, json.dumps(payload, ensure_ascii=False), delivered_at, stored_at),
                )
                self._conn.execute("COMMIT")
                return True, version, stored_at
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_context(self, scope: str, context_id: str | None) -> dict[str, Any] | None:
        if not context_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT version, payload, stored_at FROM contexts WHERE scope=? AND context_id=?",
                (scope, context_id),
            ).fetchone()
        if not row:
            return None
        return {
            "version": int(row["version"]),
            "payload": json.loads(row["payload"]),
            "stored_at": row["stored_at"],
        }

    def context_counts(self) -> dict[str, int]:
        counts = {"category": 0, "merchant": 0, "customer": 0, "trigger": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT scope, COUNT(*) AS count FROM contexts GROUP BY scope"
            ).fetchall()
        for row in rows:
            counts[row["scope"]] = int(row["count"])
        return counts

    def suppression_active(self, key: str, now: datetime) -> bool:
        if not key:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM suppressions WHERE suppression_key=?", (key,)
            ).fetchone()
        if not row:
            return False
        expires_at = row["expires_at"]
        if not expires_at:
            return True
        try:
            return datetime.fromisoformat(expires_at.replace("Z", "+00:00")) > now
        except ValueError:
            return True

    def suppress(
        self,
        key: str,
        merchant_id: str | None,
        customer_id: str | None,
        reason: str,
        expires_at: str | None = None,
    ) -> None:
        if not key:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO suppressions(suppression_key, merchant_id, customer_id, reason, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(suppression_key) DO UPDATE SET
                    reason=excluded.reason,
                    expires_at=excluded.expires_at
                """,
                (key, merchant_id, customer_id, reason, expires_at, iso_now()),
            )

    def merchant_opted_out(self, merchant_id: str, now: datetime) -> bool:
        return self.suppression_active(f"merchant_optout:{merchant_id}", now)

    def outreach_count(self, merchant_id: str, now: datetime, hours: int = 24) -> int:
        since = (now - timedelta(hours=hours)).isoformat()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS count FROM turns
                WHERE merchant_id=? AND role='vera_proactive' AND created_at>=?
                """,
                (merchant_id, since),
            ).fetchone()
        return int(row["count"])

    def create_conversation(
        self,
        conversation_id: str,
        merchant_id: str | None,
        customer_id: str | None,
        trigger_id: str | None,
        objective: str,
        outbound: str | None = None,
    ) -> None:
        now = iso_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conversations(
                    conversation_id, merchant_id, customer_id, trigger_id, objective,
                    state, last_outbound, ended, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'proposal', ?, 0, ?, ?)
                ON CONFLICT(conversation_id) DO NOTHING
                """,
                (conversation_id, merchant_id, customer_id, trigger_id, objective, outbound, now, now),
            )

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE conversation_id=?", (conversation_id,)
            ).fetchone()
        return dict(row) if row else None

    def update_conversation(
        self,
        conversation_id: str,
        *,
        state: str | None = None,
        last_outbound: str | None = None,
        ended: bool | None = None,
    ) -> None:
        fields = ["updated_at=?"]
        values: list[Any] = [iso_now()]
        if state is not None:
            fields.append("state=?")
            values.append(state)
        if last_outbound is not None:
            fields.append("last_outbound=?")
            values.append(last_outbound)
        if ended is not None:
            fields.append("ended=?")
            values.append(1 if ended else 0)
        values.append(conversation_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE conversations SET {', '.join(fields)} WHERE conversation_id=?", values
            )

    def add_turn(
        self,
        conversation_id: str,
        merchant_id: str | None,
        role: str,
        body: str,
        created_at: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO turns(conversation_id, merchant_id, role, body, body_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, merchant_id, role, body, fingerprint(body), created_at or iso_now()),
            )

    def repeated_inbound_count(self, merchant_id: str | None, body: str) -> int:
        if not merchant_id:
            return 1
        body_hash = fingerprint(body)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS count FROM turns
                WHERE merchant_id=? AND role IN ('merchant', 'customer') AND body_hash=?
                """,
                (merchant_id, body_hash),
            ).fetchone()
        return int(row["count"])

    def body_seen_in_conversation(self, conversation_id: str, body: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM turns WHERE conversation_id=? AND body_hash=? LIMIT 1",
                (conversation_id, fingerprint(body)),
            ).fetchone()
        return row is not None

    def teardown(self) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM turns")
                self._conn.execute("DELETE FROM conversations")
                self._conn.execute("DELETE FROM suppressions")
                self._conn.execute("DELETE FROM contexts")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise


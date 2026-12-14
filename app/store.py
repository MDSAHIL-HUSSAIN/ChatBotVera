from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def fingerprint(text: str) -> str:
    normalized = " ".join(text.lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def stable_hash(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def recipient_key(kind: str, merchant_id: str, customer_id: str | None, detail: str = "") -> str:
    return f"{kind}:{stable_hash([merchant_id, customer_id, detail])}"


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
            self._conn.execute("PRAGMA busy_timeout=1000")
            self._conn.execute("PRAGMA secure_delete=ON")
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
        CREATE TABLE IF NOT EXISTS reply_results (
            conversation_id TEXT NOT NULL REFERENCES conversations ON DELETE CASCADE,
            turn_number INTEGER NOT NULL,
            request_hash TEXT NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY(conversation_id, turn_number)
        );
        CREATE TABLE IF NOT EXISTS behavior_profiles (
            recipient TEXT PRIMARY KEY,
            profile TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS test_session (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            generation INTEGER NOT NULL DEFAULT 0,
            last_activity REAL
        );
        INSERT OR IGNORE INTO test_session(singleton) VALUES (1);
        """
        with self._lock:
            self._conn.executescript(schema)
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(conversations)")}
            if "plan" not in columns:
                self._conn.execute("ALTER TABLE conversations ADD COLUMN plan TEXT NOT NULL DEFAULT '{}' ")
            if "progress" not in columns:
                self._conn.execute("ALTER TABLE conversations ADD COLUMN progress TEXT NOT NULL DEFAULT '{}' ")
            legacy = self._conn.execute(
                "SELECT * FROM suppressions WHERE reason='explicit_opt_out' AND suppression_key LIKE 'merchant_optout:%'"
            ).fetchall()
            for row in legacy:
                if row["merchant_id"]:
                    self.suppress(recipient_key("optout", row["merchant_id"], row["customer_id"]), row["merchant_id"],
                                  row["customer_id"], "migrated_opt_out")
                self.clear_suppression(row["suppression_key"])

    @contextmanager
    def transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def start_request(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "UPDATE test_session SET last_activity=? WHERE singleton=1 RETURNING generation",
                (time.time(),),
            ).fetchone()
            return row["generation"]

    def generation_matches(self, expected: int) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT generation FROM test_session WHERE singleton=1").fetchone()
            return row["generation"] == expected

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
                self.start_request()
                row = self._conn.execute(
                    "SELECT version, stored_at FROM contexts WHERE scope=? AND context_id=?",
                    (scope, context_id),
                ).fetchone()
                if row and int(row["version"]) >= version:
                    self._conn.execute("COMMIT")
                    return int(row["version"]) == version, int(row["version"]), row["stored_at"]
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
        return self.suppression_active(recipient_key("optout", merchant_id, None), now) or self.suppression_active(
            f"merchant_optout:{merchant_id}", now
        )

    def outreach_suppressed(self, merchant_id: str, customer_id: str | None, topic: str, now: datetime) -> bool:
        if self.merchant_opted_out(merchant_id, now):
            return True
        return any(
            self.suppression_active(recipient_key(kind, merchant_id, customer_id, detail), now)
            for kind, detail in (("optout", ""), ("snooze", ""), ("topic_optout", topic))
        )

    def clear_suppression(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM suppressions WHERE suppression_key=?", (key,))

    def outreach_count(self, merchant_id: str, now: datetime, hours: int = 24) -> int:
        since = (now - timedelta(hours=hours)).isoformat()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS count FROM turns
                WHERE merchant_id=? AND role='vera_proactive' AND created_at>=? AND created_at<=?
                """,
                (merchant_id, since, now.isoformat()),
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
        plan: dict[str, Any] | None = None,
        progress: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        now = created_at or iso_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conversations(
                    conversation_id, merchant_id, customer_id, trigger_id, objective,
                    state, last_outbound, ended, created_at, updated_at, plan, progress
                ) VALUES (?, ?, ?, ?, ?, 'proposal', ?, 0, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO NOTHING
                """,
                (conversation_id, merchant_id, customer_id, trigger_id, objective, outbound, now, now,
                 json.dumps(plan or {}, ensure_ascii=False), json.dumps(progress or {}, ensure_ascii=False)),
            )

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE conversation_id=?", (conversation_id,)
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        for field in ("plan", "progress"):
            result[field] = json.loads(result[field])
        return result

    def update_conversation(
        self,
        conversation_id: str,
        *,
        state: str | None = None,
        last_outbound: str | None = None,
        ended: bool | None = None,
        progress: dict[str, Any] | None = None,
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
        if progress is not None:
            fields.append("progress=?")
            values.append(json.dumps(progress, ensure_ascii=False))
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

    def recent_recipient_turns(
        self, merchant_id: str, customer_id: str | None, now: datetime, *, hours: int = 24
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT t.role, t.body, t.created_at, t.conversation_id, c.plan FROM turns t
                JOIN conversations c USING (conversation_id)
                WHERE t.merchant_id=? AND c.customer_id IS ? AND t.created_at BETWEEN ? AND ?
                ORDER BY t.created_at DESC, t.id DESC LIMIT 30
                """,
                (merchant_id, customer_id, (now - timedelta(hours=hours)).isoformat(), now.isoformat()),
            ).fetchall()
        return [dict(row) for row in rows]

    def history(self, conversation_id: str) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, body, created_at FROM turns WHERE conversation_id=? ORDER BY id DESC LIMIT 12",
                (conversation_id,),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def body_seen_in_conversation(self, conversation_id: str, body: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM turns WHERE conversation_id=? AND body_hash=? AND role IN ('vera', 'vera_proactive') LIMIT 1",
                (conversation_id, fingerprint(body)),
            ).fetchone()
        return row is not None

    def read_reply(self, conversation_id: str, turn_number: int) -> tuple[int | None, dict | None]:
        with self._lock:
            latest = self._conn.execute(
                "SELECT MAX(turn_number) FROM reply_results WHERE conversation_id=?", (conversation_id,)
            ).fetchone()[0]
            row = self._conn.execute(
                "SELECT request_hash, response FROM reply_results WHERE conversation_id=? AND turn_number=?",
                (conversation_id, turn_number),
            ).fetchone()
        return latest, ({"request_hash": row["request_hash"], "response": json.loads(row["response"])} if row else None)

    def save_reply(self, conversation_id: str, turn_number: int, request_hash: str, response: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO reply_results VALUES (?, ?, ?, ?)",
                (conversation_id, turn_number, request_hash, json.dumps(response, ensure_ascii=False)),
            )

    def profile(self, merchant_id: str, customer_id: str | None) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT profile FROM behavior_profiles WHERE recipient=?", (recipient_key("profile", merchant_id, customer_id),)
            ).fetchone()
        return json.loads(row["profile"]) if row else {}

    def save_profile(self, merchant_id: str, customer_id: str | None, profile: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO behavior_profiles VALUES (?, ?) ON CONFLICT(recipient) DO UPDATE SET profile=excluded.profile",
                (recipient_key("profile", merchant_id, customer_id), json.dumps(profile, ensure_ascii=False)),
            )

    def teardown(self, *, idle_seconds: float | None = None) -> bool:
        with self.transaction():
            last_activity = self._conn.execute("SELECT last_activity FROM test_session WHERE singleton=1").fetchone()[0]
            if idle_seconds is not None and (last_activity is None or time.time() - last_activity < idle_seconds):
                return False
            self._conn.execute("DELETE FROM turns")
            self._conn.execute("DELETE FROM conversations")
            self._conn.execute("DELETE FROM suppressions")
            self._conn.execute("DELETE FROM contexts")
            self._conn.execute("DELETE FROM behavior_profiles")
            self._conn.execute("UPDATE test_session SET generation=generation+1, last_activity=NULL WHERE singleton=1")
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True


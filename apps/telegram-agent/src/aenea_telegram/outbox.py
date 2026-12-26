"""Transactional SQLite delivery queue. Does not perform network operations."""

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass

from aenea_contracts.delivery import SendText

COLUMNS = {
    "action_id",
    "command_json",
    "random_id",
    "status",
    "attempts",
    "next_attempt_at",
    "message_id",
    "error_code",
    "attempt_token",
    "dry_run_only",
}

# FloodWait applies to the account and peer across scenarios and topics.
LIVE_ELIGIBLE = """outbox.dry_run_only=0 AND NOT EXISTS (
    SELECT 1 FROM outbox AS cooldown
    WHERE cooldown.error_code='rate_limited' AND cooldown.next_attempt_at>?
      AND json_extract(cooldown.command_json,'$.destination.account_id')
          =json_extract(outbox.command_json,'$.destination.account_id')
      AND json_extract(cooldown.command_json,'$.destination.peer.kind')
          =json_extract(outbox.command_json,'$.destination.peer.kind')
      AND json_extract(cooldown.command_json,'$.destination.peer.id')
          =json_extract(outbox.command_json,'$.destination.peer.id')
)"""
COOLDOWN_INDEX = """CREATE INDEX outbox_cooldown ON outbox(next_attempt_at)
                   WHERE error_code='rate_limited'"""


def create_schema(connection: sqlite3.Connection) -> None:
    connection.execute("""CREATE TABLE outbox (
        action_id TEXT PRIMARY KEY NOT NULL,
        command_json TEXT NOT NULL,
        random_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL CHECK(status IN
            ('pending','processing','retry_wait','sent','failed','uncertain')),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL DEFAULT 0,
        message_id INTEGER,
        error_code TEXT,
        attempt_token TEXT,
        dry_run_only INTEGER NOT NULL DEFAULT 0 CHECK(dry_run_only IN (0,1))
    )""")
    connection.execute("CREATE INDEX outbox_due ON outbox(status,next_attempt_at)")
    connection.execute(COOLDOWN_INDEX)


def migrate_v3(connection: sqlite3.Connection) -> None:
    connection.execute(
        "ALTER TABLE outbox ADD COLUMN dry_run_only INTEGER NOT NULL DEFAULT 0 "
        "CHECK(dry_run_only IN (0,1))"
    )
    # V3 RaidSL commands did not identify their catalog, so leave them for dry-run.
    connection.execute("UPDATE outbox SET dry_run_only=1 WHERE action_id GLOB 'raidsl:v1:*'")
    connection.execute(COOLDOWN_INDEX)


def validate_schema(connection: sqlite3.Connection) -> None:
    if {row[1] for row in connection.execute("PRAGMA table_info(outbox)")} != COLUMNS:
        raise ValueError("Unsupported Outbox schema")


@dataclass(frozen=True)
class Delivery:
    action: SendText
    status: str
    attempts: int
    next_attempt_at: float
    random_id: int
    message_id: int | None
    error_code: str | None
    attempt_token: str | None
    dry_run_only: bool


def decode(row) -> Delivery | None:
    if row is None:
        return None
    return Delivery(
        SendText.from_dict(json.loads(row["command_json"])),
        row["status"],
        row["attempts"],
        row["next_attempt_at"],
        row["random_id"],
        row["message_id"],
        row["error_code"],
        row["attempt_token"],
        bool(row["dry_run_only"]),
    )


class SQLiteOutbox:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def enqueue(self, action: SendText, *, dry_run_only: bool = False) -> bool:
        """Caller owns transaction: state and outbound intention commit together."""
        if not self.connection.in_transaction:
            raise RuntimeError("enqueue requires an explicit transaction")
        payload = json.dumps(action.to_dict(), ensure_ascii=True, sort_keys=True)
        existing = self.connection.execute(
            "SELECT command_json,dry_run_only FROM outbox WHERE action_id=?", (action.action_id,)
        ).fetchone()
        if existing is not None:
            if existing[0] != payload or existing[1] != dry_run_only:
                raise ValueError("action_id already belongs to a different immutable command")
            return False
        self.connection.execute(
            """INSERT INTO outbox(action_id,command_json,random_id,status,dry_run_only)
               VALUES (?,?,?,'pending',?)""",
            (action.action_id, payload, secrets.randbelow(2**63 - 1) + 1, dry_run_only),
        )
        return True

    def put(self, action: SendText) -> bool:
        """Standalone producer convenience; use enqueue inside a state transaction."""
        if self.connection.in_transaction:
            return self.enqueue(action)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            result = self.enqueue(action)
            self.connection.execute("COMMIT")
            return result
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def get(self, action_id: str) -> Delivery | None:
        return decode(
            self.connection.execute(
                "SELECT * FROM outbox WHERE action_id=?", (action_id,)
            ).fetchone()
        )

    def due(
        self, *, now: float | None = None, limit: int = 100, scope=None, send: bool = False
    ) -> list[Delivery]:
        if not 1 <= limit <= 1000:
            raise ValueError("Batch limit must be 1..1000")
        query = """SELECT * FROM outbox WHERE status IN ('pending','retry_wait')
                   AND next_attempt_at<=?"""
        timestamp = time.time() if now is None else now
        params = [timestamp]
        if scope is not None:
            query += """ AND json_extract(command_json,'$.destination.account_id')=?
                AND json_extract(command_json,'$.scenario')=?
                AND json_extract(command_json,'$.destination.peer.kind')=?
                AND json_extract(command_json,'$.destination.peer.id')=?
                AND json_extract(command_json,'$.destination.thread_id') IS ?"""
            params.extend(
                (scope.account_id, scope.scenario, scope.peer_kind, scope.peer_id, scope.thread_id)
            )
        if send:
            query += f" AND {LIVE_ELIGIBLE}"
            params.append(timestamp)
        query += " ORDER BY rowid LIMIT ?"
        params.append(limit)
        return [decode(row) for row in self.connection.execute(query, params)]

    def claim(self, action_id: str, *, now: float) -> Delivery | None:
        if self.connection.in_transaction:
            raise RuntimeError("Delivery must run outside producer transactions")
        token = secrets.token_hex(16)
        cursor = self.connection.execute(
            f"""UPDATE outbox SET status='processing',attempts=attempts+1,attempt_token=?,
               error_code=NULL WHERE action_id=? AND status IN ('pending','retry_wait')
               AND next_attempt_at<=? AND {LIVE_ELIGIBLE} RETURNING *""",
            (token, action_id, now, now),
        )
        row = cursor.fetchone()
        cursor.close()
        return decode(row)

    def finish(
        self,
        delivery: Delivery,
        status: str,
        *,
        message_id: int | None = None,
        error_code: str | None = None,
        next_attempt_at: float = 0,
    ) -> bool:
        if status not in ("sent", "failed", "retry_wait", "uncertain"):
            raise ValueError("Invalid delivery outcome")
        if status == "sent" and (type(message_id) is not int or message_id <= 0):
            raise ValueError("Sent requires a message ID")
        cursor = self.connection.execute(
            """UPDATE outbox SET status=?,message_id=?,error_code=?,next_attempt_at=?,
               attempt_token=NULL WHERE action_id=? AND status='processing' AND attempt_token=?""",
            (
                status,
                message_id,
                error_code,
                next_attempt_at,
                delivery.action.action_id,
                delivery.attempt_token,
            ),
        )
        return cursor.rowcount == 1

    def mark_uncertain(self, action_id: str) -> bool:
        """Explicit operator recovery after stopping the worker. Never queues a retry."""
        return (
            self.connection.execute(
                """UPDATE outbox SET status='uncertain',error_code='interrupted',attempt_token=NULL
               WHERE action_id=? AND status='processing'""",
                (action_id,),
            ).rowcount
            == 1
        )


class ReplyTool:
    """Host-bound callable tool: requests delivery, never sends or chooses a peer.

    One instance represents one logical reply. Bind a new stable action_id for
    each subsequent reply. Can be wrapped by an agent SDK without exposing Outbox.
    """

    def __init__(self, outbox: SQLiteOutbox, action_id: str, scenario: str, destination):
        self._outbox = outbox
        self._action_id, self._scenario, self._destination = action_id, scenario, destination

    def request_reply(self, text: str) -> dict:
        action = SendText(self._action_id, self._scenario, self._destination, text)
        self._outbox.put(action)
        # 'queued' describes the intention, never claims network delivery.
        row = self._outbox.get(action.action_id)
        status = "queued" if row.status in ("pending", "retry_wait") else row.status
        return {"action_id": action.action_id, "status": status}

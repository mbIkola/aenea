"""Explicit, offline-capable processing of saved Inbox messages for auto service."""

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from aenea_auto_service import Priority
from aenea_auto_service.llm import ClassificationError, ClassificationResult

from .inbox import SQLiteInbox


class Classifier(Protocol):
    def classify(self, text: str, *, context: str | None = None) -> ClassificationResult: ...


class CaseStatus(StrEnum):
    NEW = "new"
    REVIEWED = "reviewed"
    NOT_SUITABLE = "not_suitable"


# A reply's peer, when supplied, is already a marked chat ID in the Inbox.
_LOCAL_REPLY = """parent.source=m.source AND parent.source_account_id=m.source_account_id
                  AND parent.chat_id=m.chat_id AND parent.message_id=m.reply_to_message_id
                  AND (m.reply_to_peer_id IS NULL OR m.reply_to_peer_id=m.chat_id)"""

_CASE_VIEW = """SELECT c.*, original.text, original.sender_id, original.sent_at,
                        original.topic_id, decision.decision_json
                 FROM auto_cases c
                 JOIN messages original ON (original.source, original.source_account_id,
                     original.chat_id, original.message_id) =
                     (c.source, c.source_account_id, c.chat_id, c.origin_message_id)
                 JOIN auto_service_results decision ON (decision.source,
                     decision.source_account_id, decision.chat_id, decision.message_id) =
                     (c.source, c.source_account_id, c.chat_id, c.decision_message_id)"""


def _with_decision(row: sqlite3.Row) -> dict:
    data = dict(row)
    raw = data.pop("decision_json")
    data["decision"] = json.loads(raw) if raw is not None else None
    return data


class AutoCaseEngine:
    def __init__(self, inbox: SQLiteInbox, classifier: Classifier):
        self.inbox = inbox
        self.classifier = classifier

    def process_batch(
        self, source_account_id: int, chat_id: int, *, limit: int = 100
    ) -> list[dict]:
        """Attempt each eligible message at most once per call for an explicitly chosen chat."""
        if not 1 <= limit <= 100:
            raise ValueError("Processing batch limit must be 1..100")
        if source_account_id <= 0 or chat_id >= 0:
            raise ValueError("Select the Telegram account and a marked group chat ID")

        attempted = []
        receipts = []
        for _ in range(limit):
            with self.inbox.transaction(immediate=False) as db:
                message = self._next_message(db, source_account_id, chat_id, attempted)
                if message is None:
                    break
                key = (message["source"], source_account_id, chat_id, message["message_id"])
                parent = self._parent(db, key)
            attempted.append(message["message_id"])

            case_id = parent["case_id"] if parent else None
            same_author = (
                case_id is not None
                and message["sender_id"] is not None
                and message["sender_id"] > 0
                and message["sender_id"] == parent["origin_sender"]
            )
            decision = error = None
            if case_id is None or (same_author and parent["priority"] == Priority.ORDINARY):
                try:
                    if case_id is None:
                        result = self.classifier.classify(message["text"])
                    else:
                        result = self.classifier.classify(
                            message["text"], context=parent["origin_text"]
                        )
                    decision = result.decision
                except ClassificationError as failure:
                    error = failure

            with self.inbox.transaction() as db:
                pending = db.execute(
                    """SELECT 1 FROM auto_case_pending
                       WHERE (source, source_account_id, chat_id, message_id)=(?, ?, ?, ?)""",
                    key,
                ).fetchone()
                if pending is None or self._parent(db, key) != parent:
                    # Another worker finished this message or changed the reply context.
                    continue
                receipts.append(self._save(db, key, case_id, decision, error))
        return receipts

    @staticmethod
    def _next_message(db, account_id, chat_id, attempted):
        placeholders = ", ".join("?" for _ in attempted)
        # Keep the indexed pending queue as the outer loop, with point lookups in Inbox.
        return db.execute(
            f"""SELECT q.source, q.message_id, m.sender_id, m.text
                FROM auto_case_pending q
                CROSS JOIN messages m USING (source, source_account_id, chat_id, message_id)
                WHERE q.source='telegram' AND q.source_account_id=? AND q.chat_id=?
                  AND q.message_id NOT IN ({placeholders})
                  AND NOT EXISTS (
                      SELECT 1 FROM auto_case_pending parent WHERE {_LOCAL_REPLY}
                  )
                ORDER BY q.last_attempt_at, q.message_id LIMIT 1""",
            (account_id, chat_id, *attempted),
        ).fetchone()

    @staticmethod
    def _parent(db, key):
        return db.execute(
            f"""SELECT parent.message_id, r.outcome, r.case_id, c.priority,
                       original.text AS origin_text, original.sender_id AS origin_sender
                FROM messages m JOIN messages parent ON {_LOCAL_REPLY}
                LEFT JOIN auto_service_results r ON (r.source, r.source_account_id,
                    r.chat_id, r.message_id) =
                    (parent.source, parent.source_account_id, parent.chat_id, parent.message_id)
                LEFT JOIN auto_cases c ON c.case_id=r.case_id
                LEFT JOIN messages original ON (original.source, original.source_account_id,
                    original.chat_id, original.message_id) =
                    (c.source, c.source_account_id, c.chat_id, c.origin_message_id)
                WHERE (m.source, m.source_account_id, m.chat_id, m.message_id)=(?, ?, ?, ?)""",
            key,
        ).fetchone()

    @staticmethod
    def _save(db, key, case_id, decision, error):
        now = datetime.now(UTC).isoformat()
        notify = False
        if error is not None:
            outcome = "model_error"
        elif case_id is None and decision.priority == Priority.SKIP:
            outcome = "skipped"
        elif case_id is None:
            case_id = db.execute(
                """INSERT INTO auto_cases (source, source_account_id, chat_id, origin_message_id,
                       decision_message_id, priority, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'new', ?)""",
                (*key, key[-1], decision.priority, now),
            ).lastrowid
            outcome = "opened"
            notify = decision.priority == Priority.HIGH
        elif decision is not None and decision.priority == Priority.HIGH:
            db.execute(
                """UPDATE auto_cases SET priority='high', decision_message_id=? WHERE case_id=?""",
                (key[-1], case_id),
            )
            outcome = "promoted"
            notify = True
        else:
            outcome = "linked"

        error_kind = error.kind.value if error else None
        http_status = error.status if error else None
        db.execute(
            """INSERT INTO auto_service_results (
                   source, source_account_id, chat_id, message_id, case_id, outcome,
                   decision_json, error_kind, http_status, processed_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (source, source_account_id, chat_id, message_id) DO UPDATE SET
                 case_id=excluded.case_id, outcome=excluded.outcome,
                 decision_json=excluded.decision_json, error_kind=excluded.error_kind,
                 http_status=excluded.http_status, processed_at=excluded.processed_at""",
            (
                *key,
                case_id,
                outcome,
                json.dumps(asdict(decision), ensure_ascii=False) if decision else None,
                error_kind,
                http_status,
                now,
            ),
        )
        if error is None:
            db.execute(
                """DELETE FROM auto_case_pending
                   WHERE (source, source_account_id, chat_id, message_id)=(?, ?, ?, ?)""",
                key,
            )
        else:
            db.execute(
                """UPDATE auto_case_pending SET last_attempt_at=?
                   WHERE (source, source_account_id, chat_id, message_id)=(?, ?, ?, ?)""",
                (now, *key),
            )
        if notify:
            db.execute(
                """INSERT INTO auto_case_events (case_id, kind, message_id, created_at)
                   VALUES (?, 'high_priority', ?, ?)""",
                (case_id, key[-1], now),
            )
        return {
            "message_id": key[-1],
            "case_id": case_id,
            "outcome": outcome,
            "error_kind": error_kind,
            "http_status": http_status,
        }

    def list_cases(self, *, status: CaseStatus | None = None) -> list[dict]:
        """All local cases, highest priority first. An optional filter selects operator status."""
        status = CaseStatus(status) if status is not None else None
        with self.inbox.transaction(immediate=False) as db:
            rows = db.execute(
                _CASE_VIEW
                + """ WHERE (? IS NULL OR c.status=?)
                      ORDER BY c.priority='high' DESC, c.case_id DESC""",
                (status, status),
            ).fetchall()
        return [_with_decision(row) for row in rows]

    def get_case(self, case_id: int) -> dict | None:
        """Return the card, linked Inbox messages and durable case events in one snapshot."""
        with self.inbox.transaction(immediate=False) as db:
            case = db.execute(_CASE_VIEW + " WHERE c.case_id=?", (case_id,)).fetchone()
            if case is None:
                return None
            history = db.execute(
                """SELECT m.message_id, m.sender_id, m.text, m.sent_at, m.topic_id,
                          m.reply_to_message_id, r.outcome, r.decision_json, r.processed_at
                   FROM auto_service_results r JOIN messages m USING (
                       source, source_account_id, chat_id, message_id)
                   WHERE r.case_id=? AND r.outcome!='model_error'
                   ORDER BY r.processed_at, r.rowid""",
                (case_id,),
            ).fetchall()
            events = db.execute(
                "SELECT * FROM auto_case_events WHERE case_id=? ORDER BY event_id", (case_id,)
            ).fetchall()
        return {
            **_with_decision(case),
            "messages": [_with_decision(row) for row in history],
            "events": [dict(row) for row in events],
        }

    def set_status(self, case_id: int, status: CaseStatus) -> None:
        """Persist an operator decision and its history; repeating it has no effect."""
        status = CaseStatus(status)
        with self.inbox.transaction() as db:
            row = db.execute("SELECT status FROM auto_cases WHERE case_id=?", (case_id,)).fetchone()
            if row is None:
                raise KeyError(case_id)
            if row["status"] == status:
                return
            db.execute("UPDATE auto_cases SET status=? WHERE case_id=?", (status, case_id))
            db.execute(
                """INSERT INTO auto_case_events (case_id, kind, status, created_at)
                   VALUES (?, 'status_changed', ?, ?)""",
                (case_id, status, datetime.now(UTC).isoformat()),
            )

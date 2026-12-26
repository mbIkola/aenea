"""Case Engine tables in the Inbox database."""

import sqlite3

CASE_TABLES = {"auto_cases", "auto_service_results", "auto_case_events"}


def create_case_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE auto_cases (
            case_id INTEGER PRIMARY KEY,
            source TEXT NOT NULL,
            source_account_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            origin_message_id INTEGER NOT NULL,
            decision_message_id INTEGER NOT NULL,
            priority TEXT NOT NULL CHECK (priority IN ('ordinary', 'high')),
            status TEXT NOT NULL CHECK (status IN ('new', 'reviewed', 'not_suitable')),
            created_at TEXT NOT NULL,
            FOREIGN KEY (source, source_account_id, chat_id, origin_message_id)
                REFERENCES messages (source, source_account_id, chat_id, message_id)
        )"""
    )
    db.execute(
        """CREATE TABLE auto_service_results (
            source TEXT NOT NULL,
            source_account_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            case_id INTEGER REFERENCES auto_cases (case_id),
            outcome TEXT NOT NULL CHECK (
                outcome IN ('opened', 'linked', 'promoted', 'skipped', 'model_error')
            ),
            decision_json TEXT,
            error_kind TEXT,
            http_status INTEGER,
            processed_at TEXT NOT NULL,
            PRIMARY KEY (source, source_account_id, chat_id, message_id),
            FOREIGN KEY (source, source_account_id, chat_id, message_id)
                REFERENCES messages (source, source_account_id, chat_id, message_id)
        )"""
    )
    db.execute("CREATE INDEX auto_service_results_case ON auto_service_results (case_id)")
    db.execute(
        """CREATE TABLE auto_case_events (
            event_id INTEGER PRIMARY KEY,
            case_id INTEGER NOT NULL REFERENCES auto_cases (case_id),
            kind TEXT NOT NULL CHECK (kind IN ('high_priority', 'status_changed')),
            message_id INTEGER,
            status TEXT CHECK (status IN ('new', 'reviewed', 'not_suitable')),
            created_at TEXT NOT NULL
        )"""
    )
    db.execute(
        """CREATE UNIQUE INDEX auto_case_high_priority
           ON auto_case_events (case_id) WHERE kind='high_priority'"""
    )
    db.execute("CREATE INDEX auto_case_events_case ON auto_case_events (case_id)")


def create_case_queue(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE auto_case_pending (
            source TEXT NOT NULL,
            source_account_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            last_attempt_at TEXT,
            PRIMARY KEY (source, source_account_id, chat_id, message_id),
            FOREIGN KEY (source, source_account_id, chat_id, message_id)
                REFERENCES messages (source, source_account_id, chat_id, message_id)
        )"""
    )
    db.execute(
        """CREATE INDEX auto_case_pending_order ON auto_case_pending
               (source, source_account_id, chat_id, last_attempt_at, message_id)"""
    )
    db.execute(
        """CREATE TRIGGER auto_case_enqueue AFTER INSERT ON messages
           WHEN NEW.source='telegram' AND NEW.source_account_id>0 AND NEW.chat_id<0
           BEGIN
               INSERT INTO auto_case_pending (source, source_account_id, chat_id, message_id)
                   VALUES (NEW.source, NEW.source_account_id, NEW.chat_id, NEW.message_id);
           END"""
    )
    db.execute(
        """INSERT INTO auto_case_pending
               (source, source_account_id, chat_id, message_id, last_attempt_at)
           SELECT m.source, m.source_account_id, m.chat_id, m.message_id, r.processed_at
           FROM messages m
           LEFT JOIN auto_service_results r USING (source, source_account_id, chat_id, message_id)
           WHERE m.source='telegram' AND m.source_account_id>0 AND m.chat_id<0
             AND (r.outcome IS NULL OR r.outcome='model_error')"""
    )

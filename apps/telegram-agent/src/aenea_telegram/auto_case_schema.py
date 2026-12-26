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

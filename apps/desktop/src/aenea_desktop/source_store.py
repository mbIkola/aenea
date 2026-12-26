"""Telegram source selection and display metadata in the work database."""

from dataclasses import dataclass

from aenea_auto_service.llm import Provider


@dataclass(frozen=True)
class Model:
    provider: Provider
    model: str


class SourceStore:
    def __init__(self, inbox):
        self.inbox = inbox
        with inbox.transaction() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS desktop_groups (
                    account INTEGER NOT NULL,
                    chat INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    channel INTEGER,
                    selected INTEGER NOT NULL DEFAULT 0,
                    llm INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (account, chat)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS desktop_model (
                    account INTEGER PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL
                )"""
            )

    def record(self, account, groups):
        with self.inbox.transaction() as db:
            db.executemany(
                """INSERT INTO desktop_groups (account, chat, title, channel) VALUES (?, ?, ?, ?)
                   ON CONFLICT(account, chat) DO UPDATE SET
                   title=excluded.title, channel=excluded.channel""",
                [(account, group.id, group.title, group.channel_id) for group in groups.values()],
            )

    def load(self, account):
        with self.inbox.transaction(immediate=False) as db:
            row = db.execute(
                "SELECT provider, model FROM desktop_model WHERE account=?", (account,)
            ).fetchone()
            rows = db.execute(
                "SELECT chat, llm FROM desktop_groups WHERE account=? AND selected=1", (account,)
            )
            return {row["chat"]: bool(row["llm"]) for row in rows}, (
                Model(Provider(row["provider"]), row["model"]) if row else None
            )

    def save(self, account, selected, model):
        with self.inbox.transaction() as db:
            db.execute("UPDATE desktop_groups SET selected=0, llm=0 WHERE account=?", (account,))
            db.executemany(
                "UPDATE desktop_groups SET selected=1, llm=? WHERE account=? AND chat=?",
                [(llm, account, chat) for chat, llm in selected.items()],
            )
            if model is None:
                db.execute("DELETE FROM desktop_model WHERE account=?", (account,))
            else:
                db.execute(
                    """INSERT INTO desktop_model VALUES (?, ?, ?)
                       ON CONFLICT(account) DO UPDATE SET
                       provider=excluded.provider, model=excluded.model""",
                    (account, model.provider, model.model),
                )

    def metadata(self):
        with self.inbox.transaction(immediate=False) as db:
            return {
                (row["account"], row["chat"]): (row["title"], row["channel"])
                for row in db.execute("SELECT account, chat, title, channel FROM desktop_groups")
            }

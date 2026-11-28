"""Versioned outbound commands. Host binds destination; no transport credentials here."""

from dataclasses import dataclass
from typing import Literal


def positive(value: int, name: str) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class TelegramDestination:
    account_id: int
    peer_kind: Literal["user", "chat", "channel"]
    peer_id: int
    thread_id: int | None = None
    reply_to_message_id: int | None = None

    def __post_init__(self):
        positive(self.account_id, "account_id")
        positive(self.peer_id, "peer_id")
        if self.peer_kind not in ("user", "chat", "channel"):
            raise ValueError("Unknown Telegram peer kind")
        for field in ("thread_id", "reply_to_message_id"):
            value = getattr(self, field)
            if value is not None:
                positive(value, field)
        if self.thread_id is not None and self.peer_kind != "channel":
            raise ValueError("Topics require a channel peer (supergroup)")

    def to_dict(self) -> dict:
        return {
            "transport": "telegram",
            "account_id": self.account_id,
            "peer": {"kind": self.peer_kind, "id": self.peer_id},
            "thread_id": self.thread_id,
            "reply_to_message_id": self.reply_to_message_id,
        }


@dataclass(frozen=True, slots=True)
class SendText:
    action_id: str
    scenario: str
    destination: TelegramDestination
    text: str

    def __post_init__(self):
        for name in ("action_id", "scenario"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ValueError(f"Invalid {name}")
        if not isinstance(self.destination, TelegramDestination):
            raise ValueError("Invalid destination")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("Text must not be empty")
        try:
            size = len(self.text.encode("utf-16-le")) // 2
        except UnicodeError:
            raise ValueError("Invalid text encoding") from None
        if size > 4096:
            raise ValueError("Text exceeds 4096 UTF-16 units")

    def to_dict(self) -> dict:
        return {
            "action_id": self.action_id,
            "scenario": self.scenario,
            "destination": self.destination.to_dict(),
            "payload": {"type": "text", "version": 1, "text": self.text},
        }

    @classmethod
    def from_dict(cls, value: dict) -> "SendText":
        try:
            if set(value) != {"action_id", "scenario", "destination", "payload"}:
                raise ValueError
            d, p = value["destination"], value["payload"]
            if set(d) != {"transport", "account_id", "peer", "thread_id", "reply_to_message_id"}:
                raise ValueError
            if d["transport"] != "telegram" or set(d["peer"]) != {"kind", "id"}:
                raise ValueError
            if (
                set(p) != {"type", "version", "text"}
                or p["type"] != "text"
                or type(p["version"]) is not int
                or p["version"] != 1
            ):
                raise ValueError
            return cls(
                value["action_id"],
                value["scenario"],
                TelegramDestination(
                    d["account_id"],
                    d["peer"]["kind"],
                    d["peer"]["id"],
                    d["thread_id"],
                    d["reply_to_message_id"],
                ),
                p["text"],
            )
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid outbound text command v1") from None

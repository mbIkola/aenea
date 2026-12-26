"""Scoped delivery execution. No LLM, Telegram session or producer state here."""

import asyncio
import time
from dataclasses import dataclass
from typing import Protocol

from aenea_contracts.delivery import SendText, TelegramDestination

from .outbox import Delivery, SQLiteOutbox


class PermanentFailure(Exception):
    """Known rejection before a successful delivery; raw payload is not retained."""


class RetryLater(Exception):
    def __init__(self, seconds: int):
        self.seconds = max(1, int(seconds))


@dataclass(frozen=True)
class DeliveryScope:
    account_id: int
    scenario: str
    peer_kind: str
    peer_id: int
    thread_id: int | None = None

    def __post_init__(self):
        SendText(
            "scope",
            self.scenario,
            TelegramDestination(
                self.account_id,
                self.peer_kind,
                self.peer_id,
                self.thread_id,
            ),
            "scope",
        )

    def allows(self, action: SendText) -> bool:
        d = action.destination
        return (d.account_id, action.scenario, d.peer_kind, d.peer_id, d.thread_id) == (
            self.account_id,
            self.scenario,
            self.peer_kind,
            self.peer_id,
            self.thread_id,
        )


class TextTransport(Protocol):
    async def send(self, delivery: Delivery) -> int: ...


class DeliveryWorker:
    def __init__(
        self,
        outbox: SQLiteOutbox,
        transport: TextTransport | None,
        scope: DeliveryScope,
        *,
        timeout: float = 30,
        max_attempts: int = 3,
    ):
        if timeout <= 0 or not 1 <= max_attempts <= 10:
            raise ValueError("Invalid delivery limits")
        self.outbox, self.transport, self.scope = outbox, transport, scope
        self.timeout, self.max_attempts = timeout, max_attempts

    async def process(self, action_id: str, *, send: bool = False, now: float | None = None) -> str:
        if self.outbox.connection.in_transaction:
            raise RuntimeError("Cannot deliver inside a producer transaction")
        timestamp = time.time() if now is None else now
        row = self.outbox.get(action_id)
        if row is None or row.status not in ("pending", "retry_wait"):
            return "skipped"
        if not self.scope.allows(row.action):
            return "denied"
        if row.next_attempt_at > timestamp:
            return "skipped"
        if not send:
            return "dry_run"
        if row.dry_run_only:
            return "denied"
        if self.transport is None:
            raise ValueError("Live delivery requires a transport")
        row = self.outbox.claim(action_id, now=timestamp)
        if row is None:
            return "skipped"
        status, message_id, code, next_at = "uncertain", None, None, 0
        try:
            async with asyncio.timeout(self.timeout):
                message_id = await self.transport.send(row)
            if type(message_id) is not int or message_id <= 0:
                raise ValueError("Invalid delivery receipt")
            status = "sent"
        except RetryLater as error:
            status = "retry_wait" if row.attempts < self.max_attempts else "failed"
            code = "rate_limited"
            # Live clock includes time spent waiting for a rejected request.
            next_at = (time.time() if now is None else now) + error.seconds
        except PermanentFailure:
            status, code = "failed", "rejected"
        except asyncio.CancelledError:
            self.outbox.finish(row, "uncertain", error_code="cancelled")
            raise
        except Exception:
            code = "unknown_outcome"
        if not self.outbox.finish(
            row,
            status,
            message_id=message_id if status == "sent" else None,
            error_code=code,
            next_attempt_at=next_at,
        ):
            return "uncertain"
        return status

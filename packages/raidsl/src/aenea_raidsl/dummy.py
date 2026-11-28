"""Dummy RaidSL: declare interests, claim a message, and deliberately ignore it."""

from aenea_agents.contracts import AgentResult, Card, IgnoreAction
from aenea_contracts import IncomingMessage

from .descriptor import DESCRIPTOR


class DummyRaidSLAgent:
    descriptor = DESCRIPTOR

    def handle(self, message: IncomingMessage) -> AgentResult:
        return AgentResult(
            Card("RaidSL — запрос талантов", "Это моё, но пока игнорируем."),
            IgnoreAction("dummy_agent"),
        )

"""One-pass async scenario composition. Reader callback never calls the LLM."""

from aenea_agents import AgentHub, Router
from aenea_contracts.delivery import SendText, TelegramDestination
from aenea_raidsl.dummy import DummyRaidSLAgent
from aenea_raidsl.reply import render_reply
from telethon import types, utils

from .inbox import SQLiteInbox
from .writer import DeliveryScope


def group_scope(account_id: int, chat_id: int, thread_id=None) -> DeliveryScope:
    raw, kind = utils.resolve_id(chat_id)
    if kind not in (types.PeerChat, types.PeerChannel):
        raise ValueError("Select a Telegram group with its marked chat ID")
    return DeliveryScope(
        account_id, "raid", "chat" if kind == types.PeerChat else "channel", raw, thread_id
    )


class RaidSLProcessor:
    def __init__(
        self,
        inbox: SQLiteInbox,
        agent,
        scope: DeliveryScope,
        *,
        sender_id: int,
        fixture_catalog: bool = False,
    ):
        if type(sender_id) is not int or sender_id <= 0:
            raise ValueError("Select the consenting test sender explicitly")
        self.inbox, self.agent, self.scope, self.sender_id = inbox, agent, scope, sender_id
        self.fixture_catalog = fixture_catalog
        self.router = Router(AgentHub([DummyRaidSLAgent()]))
        cls = types.PeerChat if scope.peer_kind == "chat" else types.PeerChannel
        if scope.peer_kind not in ("chat", "channel") or scope.scenario != "raid":
            raise ValueError("RaidSL worker supports group scopes only")
        self.chat_id = utils.get_peer_id(cls(scope.peer_id))

    def _writeback(self, message) -> bool:
        return (
            self.inbox._connection.execute(
                """SELECT 1 FROM outbox WHERE message_id=?
               AND json_extract(command_json,'$.destination.account_id')=?
               AND json_extract(command_json,'$.destination.peer.kind')=?
               AND json_extract(command_json,'$.destination.peer.id')=? LIMIT 1""",
                (
                    message.message_id,
                    self.scope.account_id,
                    self.scope.peer_kind,
                    self.scope.peer_id,
                ),
            ).fetchone()
            is not None
        )

    def _own_delivery_unsettled(self) -> bool:
        return (
            self.inbox._connection.execute(
                """SELECT 1 FROM outbox WHERE status IN ('processing','uncertain')
               AND json_extract(command_json,'$.destination.account_id')=?
               AND json_extract(command_json,'$.destination.peer.kind')=?
               AND json_extract(command_json,'$.destination.peer.id')=? LIMIT 1""",
                (self.scope.account_id, self.scope.peer_kind, self.scope.peer_id),
            ).fetchone()
            is not None
        )

    async def process_batch(self, *, limit=100, model=None) -> list[dict]:
        if not 1 <= limit <= 100:
            raise ValueError("Processing batch limit must be 1..100")
        if self.sender_id == self.scope.account_id and self._own_delivery_unsettled():
            return []
        messages = self.inbox.pending_dispatches(
            self.scope.account_id,
            self.chat_id,
            limit=limit,
            sender_id=self.sender_id,
            topic_id=self.scope.thread_id,
        )
        results = []
        for message in messages:
            if message.sender_id == self.scope.account_id and self._own_delivery_unsettled():
                break
            actions = ()
            dry_run_only = self.fixture_catalog
            reason = None
            if message.sender_id != self.sender_id or message.topic_id != self.scope.thread_id:
                continue
            if self._writeback(message):
                reason = "own_writeback"
            route = self.router.route(message) if reason is None else None
            if reason is not None or route.status != "matched":
                result = {"type": "raidsl_e2e", "status": reason or route.status}
            else:
                draft = await self.agent.run(message.text, model=model)
                texts = render_reply(draft)
                dry_run_only |= any(
                    build.fixture or build.recommendation is None for build in draft.builds
                )
                destination = TelegramDestination(
                    self.scope.account_id,
                    self.scope.peer_kind,
                    self.scope.peer_id,
                    self.scope.thread_id,
                    message.message_id,
                )
                actions = tuple(
                    SendText(
                        f"raidsl:v1:{self.scope.account_id}:{self.chat_id}:{message.message_id}:{index}",
                        "raid",
                        destination,
                        text,
                    )
                    for index, text in enumerate(texts)
                )
                result = {
                    "type": "raidsl_e2e",
                    "status": draft.status,
                    "character_id": draft.character_id,
                    "build_ids": [b.build_id for b in draft.builds],
                    "action_ids": [a.action_id for a in actions],
                    "usage": draft.usage,
                }
            if self.inbox.record_dispatch(
                message.key, result, actions=actions, dry_run_only=dry_run_only
            ):
                results.append({"message_id": message.message_id, **result})
        return results

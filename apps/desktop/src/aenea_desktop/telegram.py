"""Read-only transport for the Desktop source selector."""

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass

from aenea_telegram.config import AppError, load_config
from aenea_telegram.reader import check_session, reader_client
from telethon import events, types
from telethon.errors import FloodWaitError, UnauthorizedError


@dataclass(frozen=True)
class Group:
    id: int
    title: str
    channel_id: int | None = None


class Telegram:
    def __init__(self, client):
        self.client = client
        self.initial = client.session.save()

    def check(self):
        check_session(self.client.session, self.initial)

    async def catalog(self):
        async with asyncio.timeout(45):
            me = await self.client.get_me()
            self.check()
            if me is None:
                raise AppError("Сессия Telegram отозвана или не авторизована.")
            groups = {}
            async for dialog in self.client.iter_dialogs():
                entity = dialog.entity
                if isinstance(entity, types.Chat):
                    readable = not (entity.left or entity.deactivated or entity.migrated_to)
                    channel_id = None
                elif isinstance(entity, types.Channel):
                    readable = bool(entity.megagroup and not (entity.left or entity.broadcast))
                    channel_id = entity.id
                else:
                    continue
                if readable and dialog.id < 0:
                    groups[dialog.id] = Group(dialog.id, dialog.title, channel_id)
            self.check()
        return me.id, groups

    @asynccontextmanager
    async def subscribe(self, callback):
        self.client.add_event_handler(callback, events.NewMessage())
        try:
            async with asyncio.timeout(30):
                await self.client.set_receive_updates(True)
                self.check()
            yield self.client.disconnected
        finally:
            self.client.remove_event_handler(callback)


@asynccontextmanager
async def connect_telegram(*, updates):
    if "AENEA_ENV" not in os.environ:
        raise AppError(
            "Профиль Proton Pass не загружен. Укажите AENEA_DESKTOP_PASS_PROFILE "
            "и перезапустите Desktop."
        )
    config = load_config(os.environ, session_required=True)
    client = reader_client(config, receive_updates=updates, auto_reconnect=False)
    transport = Telegram(client)
    try:
        async with asyncio.timeout(30):
            await client.connect()
            transport.check()
        yield transport
    except UnauthorizedError:
        raise AppError("Сессия Telegram отозвана или не авторизована.") from None
    except FloodWaitError as error:
        raise AppError(f"Telegram ограничил запросы. Повторите через {error.seconds} с.") from None
    except (OSError, TimeoutError):
        raise AppError("Telegram недоступен или не ответил вовремя.") from None
    finally:
        await client.disconnect()

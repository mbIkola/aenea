"""One account, one Reader, one serial Case Engine worker."""

import asyncio
import os
import sqlite3

from aenea_auto_service.llm import LLMClassifier, ModelConfig, Provider
from aenea_telegram.auto_case_engine import AutoCaseEngine
from aenea_telegram.config import AppError
from aenea_telegram.inbox import SQLiteInbox
from aenea_telegram.normalization import normalize_message

from .source_store import Model, SourceStore
from .telegram import connect_telegram

MODEL_RETRY_SECONDS = 30


def model_config(model):
    if model.provider is Provider.OLLAMA:
        return ModelConfig(model.provider, model.model, timeout=20)
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise AppError("Для OpenAI запустите Desktop с OpenAI-профилем Proton Pass.")
    return ModelConfig(
        model.provider, model.model, base_url="https://api.openai.com/v1", api_key=key, timeout=20
    )


def process_one(path, classifier, account, chat):
    with SQLiteInbox(path) as inbox:
        return AutoCaseEngine(inbox, classifier).process_batch(account, chat, limit=1)


class Monitor:
    def __init__(self, inbox, *, connect=connect_telegram, classifier_factory=LLMClassifier):
        self.inbox = inbox
        self.store = SourceStore(inbox)
        self.connect = connect
        self.classifier_factory = classifier_factory
        self.account = None
        self.groups = {}
        self.selected = {}
        self.model = None
        self.classifier = None
        self.phase = "idle"
        self.error = None
        self.model_errors = {}
        self.task = None
        self.changed = asyncio.Event()
        self.stopped = asyncio.Event()

    def status(self):
        return {
            "phase": self.phase,
            "account": str(self.account) if self.account is not None else None,
            "error": self.error,
            "model_errors": list(self.model_errors.values()),
            "provider": self.model.provider if self.model else "",
            "model": self.model.model if self.model else "",
            "groups": [
                {
                    "id": str(group.id),
                    "title": group.title,
                    "selected": group.id in self.selected,
                    "llm": self.selected.get(group.id, False),
                }
                for group in sorted(self.groups.values(), key=lambda item: item.title.casefold())
            ],
        }

    def save(self, request):
        if self.phase not in {"idle", "running"} or self.account is None:
            raise AppError("Сначала загрузите группы Telegram.")
        if request.get("account") != str(self.account):
            raise AppError("Аккаунт изменился. Обновите группы.")
        provider, name = request.get("provider"), request.get("model")
        if not isinstance(provider, str) or not isinstance(name, str) or len(name) > 120:
            raise AppError("Проверьте модель и провайдера.")
        name = name.strip()
        if provider and provider not in Provider:
            raise AppError("Неизвестный провайдер.")
        model = Model(Provider(provider), name) if provider else None
        choices = request.get("groups")
        if not isinstance(choices, dict):
            raise AppError("Ожидается выбор групп.")
        available = {str(chat): chat for chat in self.groups}
        if any(chat not in available or type(llm) is not bool for chat, llm in choices.items()):
            raise AppError("В выборе есть группа, недоступная этому аккаунту.")
        selected = {available[chat]: llm for chat, llm in choices.items()}
        classifier = self.prepare(model, selected)
        self.store.save(self.account, selected, model)
        self.selected = selected
        self.model = model
        self.classifier = classifier
        self.model_errors.clear()
        self.changed.set()

    def prepare(self, model, selected):
        if model and not model.model:
            raise AppError("Укажите имя модели.")
        if not any(selected.values()):
            return None
        if model is None:
            raise AppError("Выберите провайдера для групп с разрешением LLM.")
        try:
            config = model_config(model)
        except ValueError as error:
            raise AppError(str(error)) from None
        return self.classifier_factory(config)

    def launch(self, *, read):
        if self.task is not None:
            raise AppError("Дождитесь завершения текущей операции Telegram.")
        if read:
            if self.account is None:
                raise AppError("Сначала загрузите группы Telegram.")
            if not self.selected.keys() & self.groups.keys():
                raise AppError("Выберите и сохраните хотя бы одну доступную группу.")
            self.classifier = self.prepare(self.model, self.selected)
        self.error = None
        self.model_errors.clear()
        self.stopped.clear()
        self.phase = "starting" if read else "connecting"
        self.task = asyncio.create_task(self.run(read=read))
        self.task.add_done_callback(self.finished)

    def finished(self, _task):
        self.task = None
        self.phase = "idle"

    def stop(self):
        if self.phase in {"connecting", "starting"}:
            self.phase = "stopping"
            self.task.cancel()
        elif self.phase == "running":
            self.phase = "stopping"
        self.stopped.set()
        self.changed.set()

    async def close(self):
        self.stop()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)

    async def run(self, *, read):
        try:
            async with self.connect(updates=read) as transport:
                account, groups = await transport.catalog()
                self.store.record(account, groups)
                previous = self.account
                self.account, self.groups = account, groups
                self.selected, self.model = self.store.load(account)
                if not read:
                    return
                if previous != account:
                    raise AppError(
                        "Аккаунт Telegram изменился. Проверьте выбор групп и запустите Reader."
                    )
                if not self.selected.keys() & groups.keys():
                    raise AppError("Сохранённые группы больше недоступны аккаунту.")
                self.classifier = self.prepare(self.model, self.selected)
                await self.watch(transport)
        except AppError as error:
            self.error = str(error)
        except sqlite3.Error:
            self.error = "Ошибка SQLite. Проверьте доступ к рабочей базе."
        except Exception:
            self.error = "Reader остановлен из-за ошибки Telegram или обработки Inbox."

    async def watch(self, transport):
        loop = asyncio.get_running_loop()
        failure = loop.create_future()

        async def accept(event):
            chat = event.chat_id
            if (
                failure.done()
                or self.phase != "running"
                or not event.is_group
                or chat not in self.selected
                or chat not in self.groups
                or not (getattr(event.message, "message", None) or "").strip()
            ):
                return
            try:
                transport.check()
                message = normalize_message(
                    event.message, source_account_id=self.account, chat_id=chat
                )
                await self.inbox.accept(message)
                self.changed.set()
            except Exception as error:
                if not failure.done():
                    failure.set_result(error)
                self.stop()

        async with transport.subscribe(accept) as disconnected:
            self.phase = "running"
            listener = asyncio.ensure_future(disconnected)
            worker = asyncio.create_task(self.classify_pending())
            stop = asyncio.create_task(self.stopped.wait())
            try:
                while True:
                    done, _ = await asyncio.wait(
                        {listener, worker, stop, failure},
                        timeout=1,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    transport.check()
                    if done:
                        break
                if failure.done():
                    raise failure.result()
                if listener in done and not self.stopped.is_set():
                    await listener
                    raise AppError("Соединение с Telegram прервано. Запустите Reader повторно.")
                if worker in done:
                    await worker
            finally:
                self.stop()
                listener.cancel()
                stop.cancel()
                await asyncio.gather(listener, stop, return_exceptions=True)
                await worker

    async def classify_pending(self):
        loop = asyncio.get_running_loop()
        retry_at = {}
        while not self.stopped.is_set():
            self.changed.clear()
            now = loop.time()
            more = False
            for chat in self.groups:
                if self.stopped.is_set():
                    break
                classifier = self.classifier
                if classifier is None or not self.selected.get(chat):
                    retry_at.pop(chat, None)
                    continue
                if retry_at.get(chat, 0) > now and chat in self.model_errors:
                    continue
                results = await asyncio.to_thread(
                    process_one, self.inbox.path, classifier, self.account, chat
                )
                if classifier is not self.classifier:
                    continue
                if results and results[0]["outcome"] == "model_error":
                    code = results[0]["error_kind"]
                    self.model_errors[chat] = f"{self.groups[chat].title} · ошибка модели ({code})"
                    retry_at[chat] = loop.time() + MODEL_RETRY_SECONDS
                else:
                    self.model_errors.pop(chat, None)
                    retry_at.pop(chat, None)
                    more |= bool(results)
            if more:
                continue
            delay = min(retry_at.values()) - loop.time() if retry_at else None
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
            except TimeoutError:
                pass

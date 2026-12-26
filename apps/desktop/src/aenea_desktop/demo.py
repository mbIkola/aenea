"""Populate a new database using only fixed, synthetic messages."""

from datetime import UTC, datetime, timedelta

from aenea_auto_service import Priority
from aenea_auto_service.llm import Classification, ClassificationResult, Intent, Language
from aenea_contracts import IncomingMessage
from aenea_telegram.auto_case_engine import AutoCaseEngine
from aenea_telegram.inbox import SQLiteInbox

DEMO_GROUPS = {-10001: "Автоклуб Север", -10002: "Гаражи у вокзала"}
ACCOUNT = 1
PROBLEM = "Машина не заводится после ночной стоянки. Что проверить?"
FOLLOW_UP = "Кто может приехать и починить? Машина во дворе."
DIRECT = "Посоветуйте СТО, где возьмутся заменить сцепление."
ADVICE = "На холодную слышен свист под капотом. Откуда он может идти?"
SALE = "Продаю комплект зимних колёс."

DECISIONS = {
    (PROBLEM, None): (
        Priority.ORDINARY,
        Intent.VEHICLE_PROBLEM,
        "Двигатель не запускается",
        "Автор описывает неисправность и просит совета.",
    ),
    (FOLLOW_UP, PROBLEM): (
        Priority.HIGH,
        Intent.REPAIR_REQUEST,
        "Нужен выездной ремонт",
        "В ответ на исходное сообщение автор прямо просит найти мастера с выездом.",
    ),
    (DIRECT, None): (
        Priority.HIGH,
        Intent.SERVICE_SEARCH,
        "Нужна замена сцепления",
        "Автор ищет СТО для конкретной работы.",
    ),
    (ADVICE, None): (
        Priority.ORDINARY,
        Intent.ADVICE,
        "Свист при холодном запуске",
        "Автор просит помочь определить причину свиста.",
    ),
    (SALE, None): (
        Priority.SKIP,
        Intent.OTHER,
        "Продажа колёс",
        "Запроса на ремонт нет.",
    ),
}


class DemoClassifier:
    def classify(self, text: str, *, context: str | None = None) -> ClassificationResult:
        priority, intent, summary, reason = DECISIONS[text, context]
        return ClassificationResult(
            Classification(priority, intent, Language.RU, summary, reason, None, None), None
        )


async def seed(inbox: SQLiteInbox) -> None:
    examples = [
        (1, -10001, 101, PROBLEM, None),
        (2, -10001, 102, "Стартер крутит или только щёлкает?", 1),
        (3, -10001, 101, FOLLOW_UP, 2),
        (4, -10002, 103, DIRECT, None),
        (5, -10002, 104, ADVICE, None),
        (6, -10002, 105, SALE, None),
    ]
    for message_id, group, sender, text, reply in examples:
        sent_at = datetime(2026, 12, 26, 9, tzinfo=UTC) + timedelta(minutes=message_id * 4)
        await inbox.accept(
            IncomingMessage(
                "telegram",
                ACCOUNT,
                group,
                message_id,
                sender,
                text,
                sent_at,
                sent_at,
                reply,
                None,
                None,
                1,
                "{}",
            )
        )
    engine = AutoCaseEngine(inbox, DemoClassifier())
    for group in DEMO_GROUPS:
        engine.process_batch(ACCOUNT, group)

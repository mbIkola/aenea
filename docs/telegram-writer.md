# Текстовая доставка: Outbox и TelegramWriter

Writer — транспортный исполнитель, не агент и не новый Telegram-аккаунт.
Он может использовать существующий Telethon-клиент; отдельная CLI-команда
подключает ту же StringSession из Proton Pass. Reader `watch` и dummy Dispatcher
не изменены: они не порождают исходящие сообщения автоматически.

```mermaid
sequenceDiagram
    participant P as Агент или HITL
    participant DB as SQLite Inbox и Outbox
    participant W as DeliveryWorker
    participant T as TelegramWriter
    participant TG as Telegram
    P->>DB: BEGIN: состояние + SendText
    P->>DB: COMMIT
    W->>DB: due по разрешённому scope
    W->>DB: claim: pending/retry_wait → processing
    W->>T: исполнить immutable SendText
    T->>TG: sendMessage с сохранённым random_id
    TG-->>T: Telegram message ID
    T-->>W: receipt
    W->>DB: sent + message ID
```

## Команда и адресат

```json
{
  "action_id": "raid-case-17-reply-1",
  "scenario": "raid",
  "destination": {
    "transport": "telegram",
    "account_id": 42,
    "peer": {"kind": "channel", "id": 123},
    "thread_id": null,
    "reply_to_message_id": 456
  },
  "payload": {"type": "text", "version": 1, "text": "Для какого режима нужны таланты?"}
}
```

Числа в примере условные. `account_id` — реальный положительный ID аккаунта
отправителя, проверяемый через Telegram `get_me`. `peer.id` — положительный raw ID,
**не** marked ID вида `-100…` из Reader. Тип peer обязателен: `user` — человек
или бот, `chat` — обычная группа, `channel` — супергруппа или канал. Username,
телефон и внутренняя CRM-карточка разрешаются вызывающим приложением до enqueue.

`thread_id` — topic супергруппы, `reply_to_message_id` — сообщение этого адресата.
Оба необязательны. Перед reply Writer получает целевое сообщение и проверяет
его peer и фактический topic; несовпадение или удалённая цель отклоняются до отправки.
Отсутствующий thread_id допускает General в forum-группе, но не другую тему. Topic допустим
только для peer `channel`. Модель не выбирает account, peer, topic, scenario или
`action_id`: эти значения привязывает host при выдаче tool.

Writer разрешает peer/access_hash в рамках текущего аккаунта. StringSession
не хранит постоянный entity cache: при cache miss адаптер ищет только существующий
диалог аккаунта, без вступления в группу и поиска по username/телефону.
Новый незнакомый адресат без разрешаемого peer не поддерживается.

Сейчас принимается только payload text v1, максимум 4096 UTF-16 units. Автоматического
разбиения на сообщения нет. Текст передаётся без Markdown/HTML entities и link preview.
Для фото/кнопок потребуются новые варианты payload и соответствующие обработчики.

## Транзакционный API

Обновление состояния и команда должны использовать одно соединение/транзакцию:

```python
from aenea_contracts.delivery import SendText, TelegramDestination
from aenea_telegram.inbox import SQLiteInbox

command = SendText(
    "raid-case-17-reply-1",
    "raid",
    TelegramDestination(42, "channel", 123, reply_to_message_id=456),
    "Для какого режима нужны таланты?",
)
with SQLiteInbox("local/inbox.sqlite") as inbox:
    with inbox.transaction() as connection:
        # Здесь — UPDATE состояния обработчика в той же SQLite.
        inbox.outbox.enqueue(command)
```

`enqueue` требует открытой транзакции; `put` — самостоятельный producer с собственной
короткой транзакцией. Для существующего routing-среза есть
`record_dispatch(key, result, actions=(command,))`: результат и исходящие команды
сохраняются атомарно. Повтор уже записанного dispatch не создаёт новых действий.

`ReplyTool(outbox, action_id, scenario, destination).request_reply(text)` — callable
для агента/HITL. Он только ставит команду в очередь. Внутри существующей транзакции
использует её, вне — фиксирует enqueue самостоятельно. Ответ содержит action_id
и queued, либо текущее терминальное состояние при повторе. Это ещё не SDK binding
и не автоматическое подключение отправки к RaidSL Runner; обёртку и host scope
задаст будущий обработчик. Состояние Case не создаётся этим модулем.

`action_id` обозначает **одно логическое исходящее сообщение**. Повтор с тем же
содержимым идемпотентен; другое содержимое с тем же ID отвергается. Для следующего
ответа нужен следующий ID. Транзакции не держатся во время сетевого вызова.

## CLI

Постановка, просмотр и dry-run не требуют credentials и не подключаются к Telegram:

```sh
uv run --locked --package aenea-telegram-agent aenea-telegram outbox-enqueue \
  --db local/inbox.sqlite --request-file local/reply.json

uv run --locked --package aenea-telegram-agent aenea-telegram outbox-show \
  --db local/inbox.sqlite --action-id raid-case-17-reply-1

uv run --locked --package aenea-telegram-agent aenea-telegram outbox-run \
  --db local/inbox.sqlite --account-id 42 --scenario raid \
  --peer-kind channel --peer-id 123 --limit 10
```

**Live-отправка** — та же команда с явным `--send`, через существующий reference-профиль
vault `aenea`. Подставить собственные ID и убедиться, что выбран именно тестовый peer:

```sh
pass-cli run --env-file configs/telegram/dev.reader.env.example -- \
  uv run --locked --package aenea-telegram-agent aenea-telegram outbox-run \
  --db local/inbox.sqlite --account-id 42 --scenario raid \
  --peer-kind channel --peer-id 123 --limit 10 --send
```

Разрешение действует на точный набор account + scenario + peer kind/id + thread.
Для topic требуется `--thread-id`; отсутствие флага разрешает только назначения
с `thread_id=null`. Это явная политика одного запуска, не глобальное включение
отправки. CLI выполняет один ограниченный batch и завершается; фонового daemon нет.
При rate limit или ошибке batch прекращается. Записанный FloodWait или SlowModeWait
приостанавливает live-доставку в тот же peer с того же аккаунта во всех сценариях
и топиках, даже после перезапуска и после последней попытки со статусом failed.
После паузы готовые команды отправляются в порядке постановки в очередь.

Статусы выводятся без текстов, адресатов, raw RPC payload или сессий. В SQLite
хранится исходящий текст: у файла БД должна быть та же локальная защита, что у Inbox.
Секреты там не хранятся. Сам Writer не экспортирует сообщения в Langfuse.

## Доставка и восстановление

- `pending` → `processing`: атомарный claim; competing workers не забирают одну запись.
- `sent`: сохранён Telegram message ID, повторной отправки нет.
- `retry_wait`: известный отказ FloodWait/SlowModeWait, следующая попытка не раньше
  next_attempt_at. Максимум три попытки, затем failed. Автоматического sleep нет.
- `failed`: известный постоянный отказ; автоматического повторного enqueue нет.
- `uncertain`: таймаут, отмена, неизвестная ошибка или отсутствие receipt. Telegram
  мог принять сообщение. Автоповтор запрещён.

random_id создаётся при enqueue и сохраняется между попытками. Это дополнительная
защита Telegram от повторов, **не гарантия exactly-once**. При падении после claim
запись остаётся processing: автоматического lease/requeue нет. Сначала остановить
worker и проверить Telegram, затем явно зафиксировать неопределённость:

```sh
uv run --locked --package aenea-telegram-agent aenea-telegram outbox-recover \
  --db local/inbox.sqlite --action-id raid-case-17-reply-1
```

Команда переводит только processing → uncertain и не разрешает повторную отправку.
Ручное решение о новом действии принимается после проверки доставки. Не применять
recovery к работающему worker.

Миграция Inbox v1/v2 → v5 добавляет Outbox без удаления сообщений и результатов.
При обновлении с v3 команды RaidSL без сведений о каталоге доступны для dry-run.
При обновлении с v4 это же правило применяется к ожидающим ответам
`not_found` и `needs_clarification`, которые содержат текст модели.
Перед обновлением рабочей БД остановите процессы старой версии.

## Проверки и источники

Offline-тесты покрывают атомарность, immutable IDs, scope, dry-run, claim между двумя
соединениями, ограниченные retries, uncertain, отмену и формирование raw Telegram
request с topic/reply. Fake client не выполняет живую отправку.

Семантика транспорта:
[Telethon client](https://docs.telethon.dev/en/stable/modules/client.html),
[Telegram sendMessage](https://core.telegram.org/method/messages.sendMessage),
[inputReplyToMessage](https://core.telegram.org/constructor/inputReplyToMessage).
CLI отключает автоматические RPC retries, reconnect replay и FloodWait sleep.
Writer проверяет эти настройки и отвергает небезопасный общий клиент. Для Telethon
1.x проверка включает внутренние поля client/sender; при обновлении зависимости
контракт нужно перепроверить. Для общего Reader/Writer клиент должен быть создан
с request_retries=0, auto_reconnect=False, flood_sleep_threshold=0. Текущий Reader
CLI не меняется; host также контролирует logging.

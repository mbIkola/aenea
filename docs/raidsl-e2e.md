# Первый RaidSL end-to-end

Срез связывает существующие компоненты, без общего workflow framework:

```text
Telegram update → normalize → SQLite Inbox
→ scoped async worker → AgentHub/Router → RaidSL SDK → catalog tools/CLI
→ проверенные билды → plaintext formatter
→ result + SendText в одной транзакции → Outbox → TelegramWriter → reply
```

Первое сообщение: `Guys, can you share masteries for Arbiter`.
Если режим не указан, ответ включает все доступные валидированные билды с
подписями режима/роли. Для Arbiter это General PvE и Arena Lead. При явном
`for Arena` агент выбирает mode=pvp, при `for PvE` — mode=pve. Несколько режимов
сами по себе не требуют уточнения. Персонажа и режим извлекает агент; Router
знает только фразы из общего паспорта (`masteries for`, `share masteries` и RU).

RaidSL tools получают masteries с mode=all, include_unvalidated=false. Затем
агент включает все полученные билды выбранного режима. Draft содержит `builds`,
а прежние singular-поля совместимости описывают первый билд этой коллекции.
Formatter берёт названия/порядок талантов из evidence, а не из LLM-пересказа;
отдельно указывает источник и наличие отклонённых наборов. Для `not_found`
и `needs_clarification` он использует фиксированные сообщения приложения.
Картинки, файловые URI и описания способностей в Telegram не отправляются. Длинный текст разбивается
на части до 4000 UTF-16 units, максимум восемь сообщений; превышение — ошибка
до записи любых исходящих команд. Fixture явно маркируется TEST FIXTURE.

## Запуск для тестовой группы

Из истории подтверждена **группа** Aenea testing (не broadcast-канал):
Reader `chat_id=-5303412103`, Writer `peer.kind=chat`, raw `peer.id=5303412103`.
Не подставлять эти значения для другой группы, даже если её название совпало.

Для первого прогона нужна **новая БД**, которую не обрабатывал `watch --route`:
старый dummy сохраняет терминальные dispatches, которые worker не переигрывает.
Директория runtime должна существовать.

Терминал 1 — обычный Reader, **без `--route`**:

```sh
mkdir -p runtime
pass-cli run --env-file configs/telegram/dev.reader.env.example -- \
  uv run --locked --package aenea-telegram-agent aenea-telegram watch \
  --chat-id=-5303412103 --db runtime/raidsl.e2e.sqlite3
```

`source_account_id` в событии stored — ID подключённого аккаунта. `sender_id` —
ID пользователя, который пишет тестовые вопросы. Это может быть тот же аккаунт,
если пользователь пишет из обычного Telegram-клиента, либо другой тестовый
пользователь. При необходимости посмотреть IDs уже сохранённых сообщений локально:

```sh
sqlite3 runtime/raidsl.e2e.sqlite3 \
  'SELECT source_account_id, sender_id, message_id FROM messages ORDER BY rowid DESC LIMIT 5;'
```

Не включать чужих пользователей. Явный `--allow-llm` разрешает обработку текстов
только выбранного отправителя в выбранной группе/topic; наличие ключа этого
не включает. Reader и модель запускаются раздельно, задержка модели не задерживает
Reader callback. История чата и тексты других авторов модели не передаются.

Терминал 2 — задать реальные пути к каталогу и IDs. В примерах ниже `42` и `77`
условные: заменить на фактические account_id и sender_id.

```sh
export RAIDSL_CATALOG_DIR=/absolute/catalogue
export RAIDSL_CATALOG_CLI=/absolute/raid-sl-clan/tool/champion-catalog/raid-catalog

pass-cli run --env-file configs/e2e/dev.packet.env.example -- \
  uv run --locked --package aenea-telegram-agent aenea-telegram raidsl-work \
  --db runtime/raidsl.e2e.sqlite3 --account-id 42 --chat-id=-5303412103 \
  --sender-id 77 --allow-llm
```

Это **модельная обработка с dry-run доставки**: может тратить API-баланс, сохраняет
исходящий текст в Outbox, но ничего не отправляет. Polling по умолчанию раз в
секунду, batch до 20 сообщений; `--once` делает один проход и завершает команду.
OpenAI/Packet/Ollama выбираются существующим конфигом модели; приведённый
reference-профиль использует Packet и точные Proton URI vault aenea. `.env` не
переписывается, секреты в файлы не выгружаются. Langfuse export выключен.

Чтобы ответ действительно пришёл в Telegram, остановить dry-run worker и запустить
ту же команду с **`--send`**. Она разрешает доставку только в заданный scope и
подхватывает pending-команды, подготовленные с реальным каталогом. Для live CLI
обязателен backend `cli`. Fixture-команды и старые команды RaidSL без сведений
о каталоге остаются доступны для dry-run через оба CLI. Для нового прогона сообщения,
уже обработанного с fixture, используйте новую Inbox. Writer проверяет аккаунт
сессии перед отправкой, повторного login нет.

После запуска Reader/worker пользователь пишет в группу. Система сохраняет
сообщение, получает оба билда и делает reply. Для проверки конкретного режима:
`Guys, can you share masteries for Arbiter for Arena`.

Для topic добавить один и тот же `--thread-id` worker/Writer. Текущий Reader
сохраняет topic в IncomingMessage; worker отбирает exact topic. Без thread_id
выбираются только записи с topic_id=null. Sender/topic фильтруются в SQL **до
LIMIT**, остальные сообщения остаются pending и могут обрабатываться другим scope.

## Повторы, ошибки и собственные ответы

Один worker на scope. В SQLite нет длительного LLM claim: если процесс упал
посреди вызова, после рестарта модель может быть вызвана ещё раз. Побочные эффекты
отделены: успешный dispatch и все порождённые actions фиксируются атомарно,
со стабильными ID по account/chat/message/part. Повтор update или перезапуск
не создаёт второй ответ. Модельная ошибка оставляет исходное сообщение pending,
частично созданных исходящих команд нет; worker прекращается с безопасной ошибкой.

Сохранённые message IDs собственных writeback исключаются до классификации.
Если тестовый отправитель совпадает с аккаунтом Writer, processing/uncertain
доставка блокирует обработку его новых сообщений до сверки, чтобы неизвестный
исход отправки не превратился в feedback loop. Writer не переотправляет uncertain.
CLI останавливает live-loop при failed/uncertain; записанный rate-limit соблюдается
между проходами/перезапусками. Правила восстановления: [TelegramWriter](telegram-writer.md).

Нет автоматического catch-up пропущенных Telegram updates, Case, долговременного
ожидания уточнения и связи follow-up с предыдущим ответом. Это один проход на
вопрос. Для данного сценария отсутствие режима не требует второго прохода.

## Проверка

`tests/test_raidsl_e2e.py` имитирует настоящий Telethon UpdateNewMessage, затем
исполняет реальный normalization, Inbox, Router, SDK tool loop, Outbox и Writer.
Подменяются сеть модели/Telegram и данные каталога; CI не читает Proton Pass
и не отправляет сообщения. Проверены оба режима, explicit Arena, правильный reply,
restart/dedup, scopes, model error, собственный writeback и неизвестная доставка.

Дополнительно offline smoke с реальной внешней фабрикой/CLI и scripted Model
подтвердил Arbiter raid:3560, pve-1/pvp-1 по 15 талантов, один итоговый текст.
Живая модель и Telegram-доставка в этой проверке не вызывались.

26 декабря 2026 года в Aenea testing прошёл живой прогон с Packet
`deepseek-ai-deepseek-v4-1-flash-1214` и внешним CLI-каталогом. Для Arbiter запрос
с явным Arena дал один Arena-билд, запрос без режима дал оба билда. В отдельной
проверке Writer отправил один заранее выбранный ответ на исходное сообщение.
Telegram вернул ID доставки, а Reader сохранил пришедший ответ. Worker отметил
его как `own_writeback`.

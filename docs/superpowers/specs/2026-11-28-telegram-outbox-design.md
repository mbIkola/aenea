# SQLite Outbox и TelegramWriter

Согласовано в обсуждении: текстовая доставка через тот же Telegram-аккаунт,
с отдельным интерфейсом Writer. Reader и dummy Dispatcher не отправляют.

Destination содержит transport=telegram, account_id (реальный числовой ID
Telegram-аккаунта), peer={kind:user|chat|channel,id:положительный raw ID},
thread_id и reply_to_message_id. Бот — user; супергруппа — channel.
Username/телефон разрешаются приложением до enqueue, не служат постоянным адресом.

Команда имеет стабильный action_id, scenario, destination, payload={type:text,
version:1,text}. Неизменяемая команда с тем же ID дедуплицируется, конфликт отвергается.
Будущие медиа расширяют payload. Сейчас текст без Markdown/HTML и link preview.

Outbox размещается в одной SQLite с Inbox, миграция schema v2→v3.
API транзакции позволяет сохранить состояние и enqueue вместе. Сеть вне транзакции.
Состояния: pending, processing, retry_wait, sent, failed, uncertain.
Writer забирает одну due-запись атомарно; competing workers не получают её повторно.
Незавершённый processing оператор явно переводит в uncertain, не запускает повторно.
Неопределённая ошибка/таймаут/отмена после начала попытки → uncertain.
FloodWait → ограниченные попытки с next_attempt_at; постоянный отказ → failed.
Успех хранит Telegram message ID. Raw errors/текст в diagnostics не выводятся.
Стабильный random_id сохраняется до сети. Exactly-once не обещается.

Политика разрешает ровно account + scenario + peer kind/id + thread.
По умолчанию dry-run без сети, без claim и без изменения записей.
Live CLI требует --send и явного scope; проверяет ID авторизованного аккаунта,
не входит заново. Writer может использовать существующий клиент; отдельный CLI
использует ту же Proton StringSession без локального plaintext session-файла.
Peer/access_hash разрешается Telegram-адаптером в пределах выбранного аккаунта.
Никаких autojoin, произвольных shell-команд, изображений или кнопок.

Проверки: rollback состояния+enqueue, дедупликация/конфликт, v1/v2 migration,
два соединения/claim, dry-run/deny, FloodWait, unknown outcome, cancellation,
request random_id/topic/plaintext и account mismatch. Сетевые тесты с fake client;
live-отправки без выбранного пользователем тестового адресата не выполняются.

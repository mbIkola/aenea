# Telegram Outbox Implementation Plan

> Исполнение в текущем чате по одобренной концепции; unrelated Ollama не изменять.

**Цель:** транзакционная SQLite Outbox и отдельный TelegramWriter для текста.
**Архитектура:** contracts → SQLite queue → scoped worker → Telegram adapter.
**Стек:** Python 3.13, sqlite3, Telethon, unittest, uv.

- [x] tests/test_outbox.py: сначала failing tests для rollback/enqueue,
  immutable action_id, claim/reopen, policy, dry-run, failures и schema migration.
- [x] packages/contracts/src/aenea_contracts/delivery.py: строгие dataclasses
  TelegramDestination/TextMessage/SendText, JSON roundtrip, UTF-16 лимит 4096.
- [x] apps/telegram-agent/src/aenea_telegram/outbox.py: отдельная schema-функция,
  SQL queue, durable attempts/random_id, claim CAS и guarded completion.
- [x] inbox.py: v3 migration, публичная transaction, outbox и atomic record_dispatch.
  Команды проверки: `.venv/bin/python -m unittest discover -s tests -p test_outbox.py`.
- [x] writer.py: точный DeliveryScope, dry-run, bounded worker, sanitized statuses;
  telegram_writer.py: raw SendMessageRequest, account check, topic/reply и receipt.
- [x] tests/test_writer.py: сначала failing tests SDK requests и сетевых ошибок;
  fake client вместо аккаунтов. CLI enqueue/inspect/run/recover в delivery_cli.py,
  точка входа cli.py; offline CLI tests, credentials только при явном --send.
- [x] docs/telegram-writer.md: API транзакции, CLI JSON request, явная политика,
  uncertain recovery, privacy. Не редактировать занятые README/architecture.
- [x] Полный unittest, Ruff, CLI help, uv build; независимое review; исправления.
  Сохранять отдельно от unrelated Ollama. Не отправлять живые сообщения.

Результат: 142 теста прошли, включая regression для reconnect replay и проверки
фактического topic reply. Ruff check/format и diff --check проходят. Все четыре
пакета собраны через `uv build --offline --all-packages`: сетевой build блокировался
недоступным локальным proxy. Независимое review после исправлений без блокеров.
Live-отправок не было. Изменения оставлены локально; чужие правки Ollama не тронуты.
В полном наборе сохраняется ранее наблюдавшийся SQLite ResourceWarning.

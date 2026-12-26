# План реализации локального Ollama

**Цель:** третий провайдер ручного RaidSL Runner без новых зависимостей.

**Архитектура:** существующие ModelConfig, AsyncOpenAI и Chat Completions.
Фиксированный localhost endpoint, несекретный SDK-маркер вместо ключа.

**Стек:** Python 3.13, uv, OpenAI Agents SDK, unittest, httpx2.

## Шаги

- [x] Добавить тесты в `tests/test_raidsl_config.py`: Ollama без ключа,
  игнорирование унаследованного ключа, отказ для чужого endpoint и cloud-моделей,
  изоляция клиента от proxy. Добавить Ollama в mock HTTP loop в
  `tests/test_raidsl_providers.py`. Запустить unittest и подтвердить отсутствие
  поддержки Ollama до изменения реализации.
- [x] В `packages/raidsl/src/aenea_raidsl/config.py` расширить Literal и таблицу
  endpoint значением `ollama`, использовать `chat_completions`, для него задавать
  `api_key="ollama"` без чтения ключа из env. Отклонять имена с `:cloud`/`-cloud`.
  В `provider.py` передать локальному HTTP-клиенту `trust_env=False`.
- [x] Повторить config/provider тесты; убедиться, что существующие провайдеры
  сохраняют поведение. Добавить профиль `configs/raidsl/dev.ollama.env.example`.
- [x] Обновить `docs/raidsl-runner.md`, `docs/credentials.md`, `docs/architecture.md`
  и README со ссылками/командами. Указать ограничения маленькой модели.
- [x] Выполнить unittest, ruff, help/version Telegram CLI и `uv build --all-packages`.
  Проверить diff и локальные ссылки. При доступном Ollama выполнить ручной
  синтетический smoke без установки моделей и без обращения к облаку.

## Результат проверки

120 unittest проходят, sync --locked и сборка всех четырёх пакетов проходят.
Ruff для проектных файлов проходит; полный check/format блокируется ранее
существовавшим untracked `save-openai-api-key.py`, который не изменялся.
Локальная qwen3:1.7b принимает протокол, но нестабильна: not_found вместо fixture
ready, лимит шагов и нарушение контракта. Проверки не ослаблялись.
Независимый review нашёл приоритет shell env над uv env-file; команда исправлена
явным env, исправление повторно проверено на конфликтующем облачном окружении.

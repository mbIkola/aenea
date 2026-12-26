# Aenea Desktop

Окно очереди автосервиса показывает кейсы из [Case Engine](auto-service-cases.md).
В карточке видны группа, время сообщения в локальном часовом поясе, причина
отбора и связанные сообщения. В обычной базе группа отображается по её ID
из Inbox. Кнопки «Разобран» и «Не подходит» сохраняют статус в SQLite.
Обработанные кейсы доступны через фильтры статуса.

## Офлайн-демо на macOS и Windows

Нужны Python 3.13, uv, Node.js 22.12+ или 24 LTS, стабильный Rust и
[системные зависимости Tauri 2](https://v2.tauri.app/start/prerequisites/).
На macOS нужны Xcode Command Line Tools, на Windows — MSVC Build Tools
с поддержкой C++ и WebView2.

Из корня репозитория:

```sh
uv sync --locked --all-packages --python 3.13
uv run --locked python -m aenea_desktop seed-demo runtime/desktop/demo.sqlite
cd apps/desktop
npm ci
npm run tauri dev
```

`seed-demo` выполняется один раз и отказывается перезаписывать существующую
базу. После установки зависимостей демо работает без доступа к Telegram,
моделям и сети. В очереди два кейса высокого приоритета и один обычного.
В карточке «Нужен выездной ремонт» видно три связанных сообщения. Проверьте
оба решения оператора, закройте окно и запустите его снова. Статусы должны
отображаться во вкладках «Разобранные» и «Не подходит».

По умолчанию приложение открывает только `runtime/desktop/demo.sqlite` из
этого checkout. Для другой базы перед запуском задайте абсолютный путь в
`AENEA_DESKTOP_DB`. Для проверки пустой очереди сначала создайте её командой
`uv run --locked python -m aenea_desktop init-empty runtime/desktop/empty.sqlite`
из корня. В macOS путь можно задать как `export AENEA_DESKTOP_DB="$PWD/runtime/desktop/empty.sqlite"`.
В PowerShell используйте `$env:AENEA_DESKTOP_DB = (Resolve-Path runtime/desktop/empty.sqlite).Path`.

Tauri запускает Python напрямую из `.venv` этого checkout. При нестандартном
размещении задайте абсолютный путь к интерпретатору в `AENEA_DESKTOP_PYTHON`.
При штатном выходе приложение закрывает stdin, Python закрывает SQLite и
завершается. При зависании оболочка завершает дочерний процесс принудительно.

## Проверки

Из корня запустите `uv run --locked python -m unittest discover -s tests -p test_desktop_runtime.py -v`.
В `apps/desktop` выполните `npm run build`, затем в `apps/desktop/src-tauri` —
`cargo test --locked`. Rust-тест запускает настоящий Python, сохраняет решение,
проверяет завершение через EOF и открывает ту же тестовую базу повторно.
Этот тест и сборка нативного бинарника включены в CI для macOS и Windows.

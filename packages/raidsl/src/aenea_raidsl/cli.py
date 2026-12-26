"""Manual RaidSL runs with explicitly selected catalogue tools; no Telegram Inbox."""

import argparse
import asyncio
import json
import os
from dataclasses import asdict

from .agent import RaidSLRunError
from .bootstrap import load_agent
from .config import ConfigurationError


def main() -> None:
    parser = argparse.ArgumentParser(description="RaidSL: ручной запуск без Telegram Inbox")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Ручной запрос к выбранному backend каталога")
    demo.add_argument("--character", default="Alure")
    demo.add_argument("--mode", choices=["all", "pve", "pvp"], default="all")
    ask = commands.add_parser("ask", help="Передать явно заданный ручной вопрос модели")
    ask.add_argument("--question", required=True)
    args = parser.parse_args()
    try:
        agent = load_agent(os.environ)
        question = (
            args.question
            if args.command == "ask"
            else (f"Дайте таланты на персонажа {args.character}. Режим: {args.mode}.")
        )
        result = asyncio.run(agent.run(question))
        print(json.dumps(asdict(result), ensure_ascii=True), flush=True)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ConfigurationError, RaidSLRunError) as error:
        parser.exit(1, f"{error}\n")

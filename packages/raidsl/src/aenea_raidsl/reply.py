"""Produce bounded plaintext from verified evidence, not model-invented game advice."""

from .agent import RaidSLDraft, RaidSLRunError


def split_text(text: str, *, limit: int = 4000) -> tuple[str, ...]:
    chunks, current, size = [], [], 0
    for char in text:
        units = len(char.encode("utf-16-le")) // 2
        if size + units > limit:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(char)
        size += units
    if current:
        chunks.append("".join(current))
    if len(chunks) > 8:
        raise RaidSLRunError("Ответ каталога превышает лимит восьми сообщений.")
    return tuple(chunks)


def render_reply(draft: RaidSLDraft) -> tuple[str, ...]:
    if draft.status == "not_found":
        return ("Не удалось подобрать проверенный билд. Проверьте имя чемпиона.",)
    if draft.status == "needs_clarification":
        return ("Уточните точное имя чемпиона и, если важен режим, укажите PvE или Арену.",)
    if draft.status != "ready":
        raise RaidSLRunError("Неизвестный статус ответа RaidSL.")
    if not draft.builds:
        raise RaidSLRunError("Нет проверенных билдов для текстового ответа.")
    sections = []
    sources = set()
    for observed in draft.builds:
        data = observed.recommendation
        if observed.fixture or data is None:
            sections.append(f"TEST FIXTURE — {observed.label}. Не игровая рекомендация.")
            continue
        build = data["build"]
        mode = {"pve": "PvE", "pvp": "Арена"}[build["mode"]]
        names = [data["masteries"][key]["name"] for key in build["mastery_ids"]]
        sections.append(
            f"{data['character']['canonical_name']} — {mode}: {build['label']}\n"
            + "\n".join(f"• {name}" for name in names)
        )
        if data["unvalidated_build_count"]:
            sections.append("В источнике есть отклонённые наборы; они не включены.")
        url = data["source"].get("url")
        if isinstance(url, str) and url.startswith("https://"):
            sources.add(url)
    if sources:
        sections.append("Источник: " + ", ".join(sorted(sources)))
    return split_text("\n\n".join(sections))

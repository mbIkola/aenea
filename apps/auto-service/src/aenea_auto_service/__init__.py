"""Офлайн-отбор отдельных сообщений для сценария автосервиса."""

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum


class Priority(StrEnum):
    HIGH = "high"
    ORDINARY = "ordinary"
    SKIP = "skip"


class Reason(StrEnum):
    SERVICE_SEARCH = "поиск сервиса или мастера"
    REPAIR_REQUEST = "запрос на выполнение работ"
    VEHICLE_PROBLEM = "признак неисправности"
    DIAGNOSTIC_ADVICE = "запрос совета или помощи с диагностикой"
    ADVERTISEMENT = "предложение услуг"
    SALE = "объявление о покупке или продаже"
    RESOLVED = "запрос уже закрыт"
    NEGATED = "поиск услуги отрицается"
    NO_SIGNAL = "нет признаков спроса на автосервис"


@dataclass(frozen=True)
class Decision:
    priority: Priority
    reason: Reason


def _phrases(*patterns: str) -> re.Pattern[str]:
    return re.compile(r"\b(?:" + "|".join(patterns) + r")\b")


# Границы фраз удерживают запрос и объект в одном высказывании.
_CLAUSE_BREAK = re.compile(r"[.!?;\n]+")
_QUOTED = re.compile(r"«[^»\n]*»|\"[^\"\n]*\"|(?<!\w)'[^'\n]+'(?!\w)")
_NEW_PROBLEM = re.compile(r"^(?:now|separately|теперь|отдельно)\b")

_ADVERTISEMENT = _phrases(
    r"we (?:repair|service) (?:cars|all makes|vehicles)",
    r"book (?:now|your (?:service|appointment))",
    r"ремонтируем (?:авто|машины|двигатели)",
    r"запись на (?:ремонт|диагностику) в личку",
    r"оказываем услуги автосервиса",
)
_SALE = re.compile(
    r"^(?:for sale|selling (?:my|a|the)|продаю|прода[её]м|прода[её]тся|продам|куплю)\b"
)
_RESOLVED = _phrases(
    r"(?:already )?found (?:a|the|my) (?:mechanic|repair shop)",
    r"fixed (?:it|the issue|the problem)(?: myself)?",
    r"(?:уже )?наш[её]л[аи]? (?:мастер[аов]*|сто|сервис)",
    r"мастер (?:уже )?наш[её]лся",
    r"проблем[ау] реш[её]н[аоу]?",
    r"запрос закрыт",
    r"сам[аи]? починил[аи]?",
)
_NEGATED_SEARCH = _phrases(
    r"(?:don't|do not|no longer) (?:need|want|look for) (?:a |an |any )?"
    r"(?:mechanic|garage|auto repair shop)(?: yet)?",
    r"не (?:ищу|нуж(?:ен|на|но|ны))\s+(?:мастер\w*|сто|(?:авто)?сервис\w*|автоэлектрик\w*)",
    r"(?:мастер\w*|сто|сервис\w*|диагностик\w*|ремонт)\s+не (?:ищу|нуж\w+)",
)
_NON_AUTO = _phrases(
    r"(?:for|on) (?:my |a |the )?(?:bicycle|bike|sewing machine|lawn ?mower)",
    r"(?:rent|storage|to store)\b.{0,35}\b(?:garage|tyres|tires)",
    r"(?:велосипед\w*|швейн\w+ машин\w+|газонокосил\w*)",
)

_SERVICE_EN = r"(?:mechanics?\b(?!'s)|auto repair shops?|repair shops?|garages?)"
_SERVICE_RU = r"(?:сто|автосервис\w*|автомеханик\w*|автоэлектрик\w*|моторист\w*|мастер\w*)"
_SERVICE_SEARCH = _phrases(
    r"(?:looking for|searching for|(?:can|could) (?:anyone|you) recommend|"
    r"recommendations for|(?:anyone|you) knows?|^need|i (?:still )?need)"
    r"\s+(?:(?:an?|any|some|for|good|decent|honest|local|reliable|trustworthy),?\s+){0,5}"
    + _SERVICE_EN,
    r"(?:local|garage|mechanic|repair shop) recommendations",
    r"(?:посоветуй(?:те)?|кто посоветует|порекомендуй(?:те)?|ищу|нуж(?:ен|на|но|ны)|где найти)"
    r"\s+(?:(?:хорош\w+|над[её]жн\w+|толков\w+)\s+){0,3}" + _SERVICE_RU,
    r"(?:у кого есть|поделитесь|дайте)\s+(?:контакт\w*|номер\w*)"
    r"\s+(?:(?:хорош\w+|над[её]жн\w+|толков\w+)\s+){0,3}" + _SERVICE_RU,
)
_REPAIR_REQUEST = _phrases(
    r"(?:where can i get|who can|can anyone)\b.{0,65}\b"
    r"(?:brakes?|clutch|timing belt|starter|alternator)\b.{0,28}\b(?:repaired|replaced|fixed)",
    r"(?:who can|can anyone)\b.{0,28}\b(?:fix|repair|replace|diagnose)"
    r"\b.{0,35}\b(?:car|vehicle|engine|brakes?|clutch|starter)",
    r"(?:i'll pay|will pay) (?:someone|anyone)\b.{0,60}\b"
    r"(?:look at|fix|repair|diagnose)\s+(?:my|our|the) (?:car|van|vehicle|engine)",
    r"кто\s+(?:(?:может|сможет|возьм[её]тся)\b.{0,30}\b"
    r"(?:заменить|починить|отремонтировать|посмотреть|проверить)|"
    r"заменит|починит|отремонтирует)\b.{0,30}\b"
    r"(?:авто|машин\w*|двигател\w*|сцеплен\w*|коробк\w*|тормоз\w*|стартер\w*|кол[её]са)",
    r"куда (?:отдать|отвезти|пригнать)\b.{0,40}\bна (?:ремонт|диагностику|замену)"
    r"\s+(?:двигател\w*|ремня|сцеплен\w*|коробк\w*|тормоз\w*|стартер\w*)",
)
# Короткая просьба об исполнителе может опираться на поломку из того же сообщения.
_REPAIR_REQUEST_WITH_CONTEXT = _phrases(
    r"кто (?:может|сможет)\b.{0,35}\b(?:починить|отремонтировать)",
    r"(?:who can|can anyone)\b.{0,35}\b(?:fix|repair) (?:it|this)",
)
_VEHICLE_PROBLEM = _phrases(
    r"check engine(?: light)?",
    r"abs (?:warning )?light",
    r"(?:car|engine|starter|авто|машина|двигатель|стартер)\b.{0,30}\b"
    r"(?:won't (?:start|crank|fire up)|died|overheating|stalls?|не завод\w+|"
    r"не крут\w+|глох\w+|перегрева\w+|д[её]рга\w+)",
    r"(?:knocking|grinding|squeaking) (?:sound|noise)\b.{0,45}\b"
    r"(?:wheel|engine|brak(?:es?|ing)|accelera\w+)",
    r"(?:puddle under|coolant leaking from) (?:my|the) car",
    r"overheating (?:in traffic|at idle|on the motorway)",
    r"теч[её]т (?:масло|антифриз)",
    r"(?:руль|машин\w+) вибриру\w+",
    r"(?:скрежет|скрип) при торможении",
)
_DIAGNOSTIC_ADVICE = _phrases(
    r"(?:obd2?|code reader) (?:scanner )?(?:i could borrow|to borrow)",
    r"(?:can|could) i borrow (?:an? |your )?(?:obd2? scanner|code reader)",
    r"(?:why|how|any ideas)\b.{0,65}\b(?:service light|obd2? code|error code on my car)",
    r"(?:одолжить|взять на время)\b.{0,25}\b(?:obd2?|автосканер\w*)",
)


def classify(text: str) -> Decision:
    """Определяет приоритет и причину по одному сообщению."""
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    normalized = _QUOTED.sub(" ", normalized)
    clauses = [" ".join(part.split()) for part in _CLAUSE_BREAK.split(normalized)]
    if any(_ADVERTISEMENT.search(clause) for clause in clauses):
        return Decision(Priority.SKIP, Reason.ADVERTISEMENT)
    if any(_SALE.match(clause) for clause in clauses):
        return Decision(Priority.SKIP, Reason.SALE)

    active_clauses = []
    resolved = False
    for clause in clauses:
        if _RESOLVED.search(clause):
            active_clauses.clear()
            resolved = True
        elif not resolved or _NEW_PROBLEM.match(clause):
            active_clauses.append(clause)
            resolved = False

    negated = False
    signals = []
    for clause in active_clauses:
        if _NON_AUTO.search(clause):
            continue
        clause, removed = _NEGATED_SEARCH.subn(" ", clause)
        negated |= bool(removed)
        signals.append(clause)

    has_problem = any(_VEHICLE_PROBLEM.search(clause) for clause in signals)
    for clause in signals:
        if _SERVICE_SEARCH.search(clause):
            return Decision(Priority.HIGH, Reason.SERVICE_SEARCH)
        if _REPAIR_REQUEST.search(clause) or (
            has_problem and _REPAIR_REQUEST_WITH_CONTEXT.search(clause)
        ):
            return Decision(Priority.HIGH, Reason.REPAIR_REQUEST)
    if has_problem:
        return Decision(Priority.ORDINARY, Reason.VEHICLE_PROBLEM)
    if any(_DIAGNOSTIC_ADVICE.search(clause) for clause in signals):
        return Decision(Priority.ORDINARY, Reason.DIAGNOSTIC_ADVICE)
    if resolved:
        return Decision(Priority.SKIP, Reason.RESOLVED)
    if negated:
        return Decision(Priority.SKIP, Reason.NEGATED)
    return Decision(Priority.SKIP, Reason.NO_SIGNAL)

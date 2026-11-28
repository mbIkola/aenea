"""RaidSL passport, shared by dummy routing and the real scenario worker."""

from aenea_agents.contracts import AgentDescriptor

DESCRIPTOR = AgentDescriptor(
    agent_id="raidsl",
    description="Запросы талантов RAID: Shadow Legends.",
    trigger_phrases=(
        "дайте таланты",
        "подскажите таланты",
        "таланты на",
        "таланты для",
        "share masteries",
        "masteries for",
        "masteries on",
    ),
)

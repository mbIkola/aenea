"""Explicit application composition shared by manual CLI and the scenario worker."""

import logging
from collections.abc import Mapping

from .agent import RaidSLAgent
from .catalog import load_fixture_services
from .catalog_cli import CatalogCLISettings, CatalogCLITools
from .config import ConfigurationError, load_model_config
from .runtime_tools import FixtureTools


def load_agent(env: Mapping[str, str]) -> RaidSLAgent:
    for name in ("openai", "openai.agents", "httpx", "httpx2", "httpcore", "httpcore2"):
        logger = logging.getLogger(name)
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        logger.disabled = True
    config = load_model_config(env)
    backend = env.get("RAIDSL_CATALOG_BACKEND", "fixture")
    if backend == "fixture":
        tools = FixtureTools(*load_fixture_services())
    elif backend == "cli":
        tools = CatalogCLITools(CatalogCLISettings.from_env(env))
    else:
        raise ConfigurationError("RAIDSL_CATALOG_BACKEND должен быть fixture либо cli.")
    return RaidSLAgent(config, tools)

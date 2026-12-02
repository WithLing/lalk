"""Bumblehive agent integration."""

from ..prompts.pipeline import (
    DEFAULT_ROLE_INSTRUCTIONS,
    VOICE_AGENT_INSTRUCTIONS,
    compose_voice_agent_instructions,
)
from .bumblehive import AgentTurn, BumblehiveAgent

__all__ = [
    "AgentTurn",
    "BumblehiveAgent",
    "DEFAULT_ROLE_INSTRUCTIONS",
    "VOICE_AGENT_INSTRUCTIONS",
    "compose_voice_agent_instructions",
]

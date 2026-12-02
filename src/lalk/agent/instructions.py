"""Compatibility imports; pipeline prompts are maintained in lalk.prompts."""

from ..prompts.pipeline import (
    DEFAULT_ROLE_INSTRUCTIONS,
    VOICE_AGENT_INSTRUCTIONS,
    compose_voice_agent_instructions,
)

__all__ = [
    "DEFAULT_ROLE_INSTRUCTIONS",
    "VOICE_AGENT_INSTRUCTIONS",
    "compose_voice_agent_instructions",
]

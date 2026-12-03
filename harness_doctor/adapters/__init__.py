"""Provider adapter registry."""

from .antigravity import AntigravityAdapter
from .base import Adapter
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter

ADAPTERS = {adapter.name: adapter for adapter in (ClaudeCodeAdapter, CodexAdapter, AntigravityAdapter)}
ALL_PROVIDER_NAMES = tuple(ADAPTERS)


def get_adapters(providers: list[str], salt: str) -> list[Adapter]:
    return [ADAPTERS[provider](salt=salt) for provider in providers]

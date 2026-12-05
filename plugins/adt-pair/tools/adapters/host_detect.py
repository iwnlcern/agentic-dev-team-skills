"""Resolve a host from the hook input, never from inherited adapter settings."""

from collections.abc import Mapping
from typing import Literal


CLAUDE_ONLY_FIELDS = frozenset(("prompt_id", "effort", "scratchpad_dir"))


def hook_host(payload: Mapping[str, object], environ: Mapping[str, str]) -> Literal["claude-code", "codex"] | None:
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    if environ.get("CLAUDE_CODE_SESSION_ID") == session:
        return "claude-code"
    if "turn_id" in payload and CLAUDE_ONLY_FIELDS.isdisjoint(payload):
        return "codex"
    return None

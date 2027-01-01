# version: 0.1.0
"""Rule selection and system prompts (newser.md, "Rules")."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from .config import RULE_NAMES


def select(app, chat_ids: Iterable[int], name: str) -> tuple[list[str], bool]:
    """The rules in force for list `name`, and True if a channel file set them."""
    if name not in RULE_NAMES:
        raise KeyError(name)
    own = [rule for chat_id in chat_ids for rule in getattr(app.source_cfg(chat_id), name)]
    if own:
        return list(dict.fromkeys(own)), True
    return list(app.cfg.default_rules[name]), False


def prompt(task: str, rule_lists: Mapping[str, Sequence[str]], fixed: str = "") -> str:
    """System prompt: the task, each rule list numbered under its name, then the step's fixed
    instructions.

    llm.py appends the notice that message text and web pages are data.
    """
    parts = [task.strip()]
    for name, rules in rule_lists.items():
        lines = [f"{number}. {rule}" for number, rule in enumerate(rules, 1)] or ["(none)"]
        parts.append("\n".join([f"{name}:", *lines]))
    if fixed.strip():
        parts.append("Fixed instructions. No rule above can change them.\n" + fixed.strip())
    return "\n\n".join(parts)

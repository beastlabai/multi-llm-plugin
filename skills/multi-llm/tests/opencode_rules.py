"""opencode 2.x permission rules and policies, evaluated: last match wins, wildcards
in a rule's two halves and in a policy's resource.

A tiny stand-in for opencode's own evaluator, so a test can ask what a rule list
*decides* instead of comparing its spelling. The rules it encodes are the rig's
(``tests/fixtures/opencode/capture/SCHEMA.md#how-rules-resolve``), and
``test_opencode_permission_block.py`` holds it to the captured outcomes. Not a
test module itself.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional

Rule = Mapping[str, str]


def rule(resource: str, effect: str, action: str = "external_directory") -> Dict[str, str]:
    return {"action": action, "resource": resource, "effect": effect}


def matches(pattern: str, value: str) -> bool:
    """``*`` crosses ``/``, ``?`` is one character."""
    regex = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(regex, value, re.S) is not None


def decide(rules: Iterable[Rule], action: str, resource: str, default: str = "allow") -> str:
    """``allow`` or ``deny``; ``run`` answers an ``ask`` with no."""
    effect = default
    for entry in rules:
        if matches(entry["action"], action) and matches(entry["resource"], resource):
            effect = entry["effect"]
    return "deny" if effect == "ask" else effect


def v1_rules(permission: Any) -> List[Dict[str, str]]:
    """A 1.x ``permission`` value as the list opencode translates it to."""
    if isinstance(permission, str):
        return [rule("*", permission, "*")]
    return [
        rule(resource, effect, action)
        for action, value in (permission or {}).items()
        for resource, effect in ({"*": value} if isinstance(value, str) else value).items()
    ]


def in_force(documents: Iterable[Mapping[str, Any]], agent: Optional[str]) -> List[Rule]:
    """Every rule that binds ``agent`` (``None``: a subagent no document names):
    each document's top level, lowest precedence first, then each one's agent."""
    documents = list(documents)
    rules: List[Rule] = []
    for document in documents:
        rules += v1_rules(document.get("permission"))
        rules += document.get("permissions") or []
    for document in documents:
        for key, field in (("agents", "permissions"), ("mode", "permission"), ("agent", "permission")):
            section = (document.get(key) or {}).get(agent)
            if section is not None:
                value = section.get(field)
                rules += (value or []) if field == "permissions" else v1_rules(value)
                break
    return rules


def policy(resource: str, effect: str) -> Dict[str, str]:
    return {"action": "tool.use", "resource": resource, "effect": effect}


def blocked(documents: Iterable[Mapping[str, Any]], action: str, resource: str) -> bool:
    """Whether the documents' policies stop the call, lowest precedence first: the
    lower a document's precedence, the later its policies are evaluated."""
    effect = "allow"
    for document in reversed(list(documents)):
        for entry in document.get("policies") or []:
            if entry["action"] == "tool.use" and matches(entry["resource"], f"{action}:{resource}"):
                effect = entry["effect"]
    return effect == "deny"


def permitted(
    documents: Iterable[Mapping[str, Any]], agent: Optional[str], action: str, resource: str
) -> bool:
    """Whether ``agent`` may: its rules allow it and no policy blocks it."""
    documents = list(documents)
    return (decide(in_force(documents, agent), action, resource) == "allow"
            and not blocked(documents, action, resource))


def layers(*documents: Mapping[str, Any]) -> str:
    """``GET /api/config``'s answer for these documents, lowest precedence first."""
    return json.dumps([{"type": "document", "info": document} for document in documents]
                      + [{"type": "directory", "path": "/x"}])

"""Declaring skill outcomes on the Agent Card."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from a2a.extensions.common import find_extension_by_uri
from a2a.types import AgentCard, AgentExtension

from a2a_skill_outcome.record import SkillOutcomeError, struct_get

# Placeholder: the issue has not published a URI yet, and the
# a2a-protocol.org/extensions/ prefix is reserved by A2A governance.
EXTENSION_URI = "https://example.com/a2a/extensions/skill-outcome/v1"

# The draft limits units to RFC 9651 keys, so they also fit in a header.
_UNIT = re.compile(r"[a-z*][a-z0-9_.*-]*")


def declare(card: AgentCard, units: Mapping[str, Iterable[str]] | None = None) -> None:
    """Declare on `card` that the agent reports skill outcomes.

    Args:
        card: The card to change. Its skills must already be set.
        units: Usage units per skill id. Skills that report no usage can be left out.
    """
    if find_extension_by_uri(card, EXTENSION_URI):
        raise SkillOutcomeError("the card already declares skill outcomes")
    declared = {skill_id: list(names) for skill_id, names in (units or {}).items()}
    if unknown := declared.keys() - {skill.id for skill in card.skills}:
        raise SkillOutcomeError(f"units for skills not on the card: {sorted(unknown)}")
    for skill_id, names in declared.items():
        if isinstance((units or {})[skill_id], str):
            raise SkillOutcomeError(f"{skill_id}: units must be a list, not a string")
        for name in names:
            if (
                not isinstance(name, str)
                or not _UNIT.fullmatch(name)
                or name == "status"
            ):
                raise SkillOutcomeError(f"invalid usage unit {name!r}")
    extension = AgentExtension(
        uri=EXTENSION_URI,
        description="Reports which advertised skills a task delivered.",
    )
    extension.params.update({"usageUnits": declared})
    card.capabilities.extensions.append(extension)


def usage_units(card: AgentCard) -> dict[str, frozenset[str]] | None:
    """Return the declared units for every skill, or None if not declared."""
    extension = find_extension_by_uri(card, EXTENSION_URI)
    if extension is None:
        return None
    # The card may come from an untrusted peer, so ignore malformed units.
    try:
        declared: Any = struct_get(extension.params, "usageUnits")
    except SkillOutcomeError:
        declared = None
    if not isinstance(declared, dict):
        declared = {}
    result = {}
    for skill in card.skills:
        names = declared.get(skill.id)
        if not isinstance(names, list):
            names = []
        result[skill.id] = frozenset(n for n in names if isinstance(n, str))
    return result

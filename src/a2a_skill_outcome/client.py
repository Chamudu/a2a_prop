"""Consumer side: reading and metering skill outcomes."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from a2a.types import AgentCard, StreamResponse, Task, TaskStatusUpdateEvent

from a2a_skill_outcome.card import EXTENSION_URI, usage_units
from a2a_skill_outcome.record import SkillOutcome, parse_record, struct_get


def read_record(
    source: Task | TaskStatusUpdateEvent | StreamResponse,
) -> list[SkillOutcome] | None:
    """Return the record carried by a task or event.

    The record is cumulative, so in a stream only the last one matters.

    Returns:
        The outcomes, or None if there is no record. An empty list is a record:
        the agent reports that it applied no skills.

    Raises:
        SkillOutcomeError: The record is malformed. Discard the record, not the task.
    """
    if isinstance(source, StreamResponse):
        kind = source.WhichOneof("payload")
        if kind == "task":
            source = source.task
        elif kind == "status_update":
            source = source.status_update
        else:
            return None
    if EXTENSION_URI not in source.metadata.fields:
        return None
    return parse_record(struct_get(source.metadata, EXTENSION_URI))


@dataclass(frozen=True)
class Reading:
    """How a metering consumer should read one skill.

    `claim` is the agent's own report, never verified evidence. When it is None
    the agent made no claim, which is unknown and not the same as NOT_ATTEMPTED.
    """

    skill_id: str
    claim: SkillOutcome | None
    unverifiable: tuple[str, ...] = ()


def meter(card: AgentCard, outcomes: Iterable[SkillOutcome] | None) -> list[Reading]:
    """Match a record against a card, with one reading per skill.

    Pass the card as it was when the task started. Entries that do not match it
    are kept and marked unverifiable, as the draft asks.
    """
    units = usage_units(card) or {}
    claims = {outcome.skill_id: outcome for outcome in outcomes or []}
    readings = []
    for skill_id in dict.fromkeys([*(s.id for s in card.skills), *claims]):
        claim = claims.get(skill_id)
        problems: list[str] = []
        if claim and skill_id not in {s.id for s in card.skills}:
            problems.append("skill is not on the card")
        elif claim:
            extra = claim.usage.keys() - units.get(skill_id, frozenset())
            problems += [f"unit {unit!r} is not declared" for unit in sorted(extra)]
        readings.append(Reading(skill_id, claim, tuple(problems)))
    return readings

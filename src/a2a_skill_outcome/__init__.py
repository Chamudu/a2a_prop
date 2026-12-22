"""Skill outcomes (a2aproject/A2A#2670) as a data-only A2A extension."""

from a2a_skill_outcome.card import EXTENSION_URI, declare, usage_units
from a2a_skill_outcome.client import Reading, is_stale, meter, read_record
from a2a_skill_outcome.record import OutcomeStatus, SkillOutcome, SkillOutcomeError
from a2a_skill_outcome.server import SkillOutcomeUpdater

__all__ = [
    "EXTENSION_URI",
    "OutcomeStatus",
    "Reading",
    "SkillOutcome",
    "SkillOutcomeError",
    "SkillOutcomeUpdater",
    "declare",
    "is_stale",
    "meter",
    "read_record",
    "usage_units",
]

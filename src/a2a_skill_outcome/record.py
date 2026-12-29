"""The skill outcome record: data model, wire format and merge rules."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import reduce
from typing import Any

from google.protobuf import json_format
from google.protobuf.struct_pb2 import Struct

RECORD_KEY = "skillOutcomes"
RECORDED_AT_KEY = "recordedAt"
TASK_STATE_KEY = "taskState"
WORK_KEY = "work"


class SkillOutcomeError(ValueError):
    """A skill outcome, or a record of them, breaks the rules of the draft."""


class OutcomeStatus(str, Enum):
    """Result of one skill. Values are the ProtoJSON names from the draft."""

    COMPLETED = "SKILL_OUTCOME_STATUS_COMPLETED"
    PARTIAL = "SKILL_OUTCOME_STATUS_PARTIAL"
    FAILED = "SKILL_OUTCOME_STATUS_FAILED"
    NOT_ATTEMPTED = "SKILL_OUTCOME_STATUS_NOT_ATTEMPTED"


# How many applications of a skill have each status.
Work = dict[OutcomeStatus, int]


@dataclass(frozen=True)
class SkillOutcome:
    """What the agent claims it delivered for one advertised skill."""

    skill_id: str
    status: OutcomeStatus
    artifact_ids: tuple[str, ...] = ()
    usage: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.skill_id, str) or not self.skill_id:
            raise SkillOutcomeError("skillId must be a non-empty string")
        for unit, quantity in self.usage.items():
            if (
                isinstance(quantity, bool)
                or not isinstance(quantity, (int, float))
                or not math.isfinite(quantity)
                or quantity < 0
            ):
                raise SkillOutcomeError(
                    f"{self.skill_id}: quantity for {unit!r} must be a finite, "
                    f"non-negative number, got {quantity!r}"
                )

    def then(self, later: SkillOutcome) -> SkillOutcome:
        """Combine with a later application of the same skill.

        Usage is summed, and the result is COMPLETED only if every application
        completed. An earlier NOT_ATTEMPTED was never an application, so it is
        superseded once the skill runs.
        """
        return self.plus(later, _combine(self.status, later.status))

    def plus(self, later: SkillOutcome, status: OutcomeStatus) -> SkillOutcome:
        """Sum the usage and join the artifacts of both, with the given status."""
        usage = dict(self.usage)
        for unit, quantity in later.usage.items():
            usage[unit] = usage.get(unit, 0) + quantity
        return SkillOutcome(
            skill_id=self.skill_id,
            status=status,
            artifact_ids=tuple(dict.fromkeys(self.artifact_ids + later.artifact_ids)),
            usage=usage,
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the ProtoJSON form, leaving out empty optional fields."""
        out: dict[str, Any] = {"skillId": self.skill_id, "status": self.status.value}
        if self.artifact_ids:
            out["artifactIds"] = list(self.artifact_ids)
        if self.usage:
            out["usageQuantities"] = [
                {"unit": unit, "quantity": quantity}
                for unit, quantity in self.usage.items()
            ]
        return out

    @classmethod
    def from_dict(cls, data: Any) -> SkillOutcome:
        """Parse the ProtoJSON form. The input may come from an untrusted peer."""
        if not isinstance(data, dict):
            raise SkillOutcomeError("a skill outcome must be an object")
        try:
            status = OutcomeStatus(data.get("status"))
        except ValueError as e:
            raise SkillOutcomeError(f"unknown status {data.get('status')!r}") from e
        artifact_ids = _as_list(data, "artifactIds")
        if not all(isinstance(a, str) for a in artifact_ids):
            raise SkillOutcomeError("artifactIds must be strings")
        usage: dict[str, float] = {}
        for item in _as_list(data, "usageQuantities"):
            unit = item.get("unit") if isinstance(item, dict) else None
            if not isinstance(unit, str) or unit in usage:
                raise SkillOutcomeError("usageQuantities needs one entry per unit")
            usage[unit] = item.get("quantity")
        return cls(data.get("skillId", ""), status, tuple(artifact_ids), usage)


def dump_record(
    outcomes: Iterable[SkillOutcome],
    recorded_at: str | None = None,
    task_state: str | None = None,
    work: Mapping[str, Work] | None = None,
) -> dict[str, Any]:
    """Return the value stored under the extension URI in metadata.

    `recorded_at` and `task_state` are the timestamp and the state of the status
    published with the record.
    `work` counts each skill's applications by status, for a retry in a later
    message. A skill applied once is left out, since its status says the same.
    """
    record: dict[str, Any] = {RECORD_KEY: [outcome.to_dict() for outcome in outcomes]}
    if recorded_at:
        record[RECORDED_AT_KEY] = recorded_at
    if task_state:
        record[TASK_STATE_KEY] = task_state
    counts = {
        skill_id: {status.name.lower(): n for status, n in counts.items() if n}
        for skill_id, counts in (work or {}).items()
        if sum(counts.values()) > 1
    }
    if counts:
        record[WORK_KEY] = counts
    return record


def parse_record(value: Any) -> list[SkillOutcome]:
    """Parse the value stored under the extension URI in metadata."""
    if not isinstance(value, dict) or RECORD_KEY not in value:
        raise SkillOutcomeError(f"record must be an object with {RECORD_KEY!r}")
    outcomes = [SkillOutcome.from_dict(item) for item in _as_list(value, RECORD_KEY)]
    if len({o.skill_id for o in outcomes}) != len(outcomes):
        raise SkillOutcomeError("a skillId is listed more than once")
    return outcomes


def parse_work(value: Any, outcome: SkillOutcome) -> Work:
    """Return the counts stored with a record for one skill.

    If they are missing, malformed or do not match the outcome's status, the
    outcome counts as one application.
    """
    try:
        counts = {
            OutcomeStatus[name.upper()]: int(n)
            for name, n in value[WORK_KEY][outcome.skill_id].items()
            if n >= 1
        }
        if status_of(counts) is outcome.status:
            return counts
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        pass
    return {outcome.status: 1}


def status_of(work: Work) -> OutcomeStatus:
    """Combine the statuses of a skill's applications into one.

    Raises:
        TypeError: There are no applications.
    """
    return reduce(_combine, (status for status in OutcomeStatus if work.get(status)))


def struct_get(struct: Struct, key: str) -> Any:
    """Return one value of a Struct as plain Python, or None if it is missing.

    Only `key` is converted, so a value elsewhere that JSON cannot represent,
    such as NaN, does no harm.
    """
    if key not in struct.fields:
        return None
    try:
        return json_format.MessageToDict(struct.fields[key])
    except (ValueError, json_format.Error) as e:
        raise SkillOutcomeError(f"{key} is not valid JSON: {e}") from e


def _as_list(data: dict[str, Any], key: str) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise SkillOutcomeError(f"{key} must be a list")
    return value


def _combine(earlier: OutcomeStatus, later: OutcomeStatus) -> OutcomeStatus:
    if earlier in (later, OutcomeStatus.NOT_ATTEMPTED):
        return later
    if {earlier, later} == {OutcomeStatus.FAILED, OutcomeStatus.NOT_ATTEMPTED}:
        return OutcomeStatus.FAILED
    return OutcomeStatus.PARTIAL

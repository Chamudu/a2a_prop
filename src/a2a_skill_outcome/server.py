"""Agent side: a TaskUpdater that reports skill outcomes."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from a2a.helpers import new_task_from_user_message
from a2a.server.agent_execution import RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import AgentCard, Message, Part, Task, TaskState
from google.protobuf.timestamp_pb2 import Timestamp

from a2a_skill_outcome.card import EXTENSION_URI, usage_units
from a2a_skill_outcome.client import read_record
from a2a_skill_outcome.record import (
    OutcomeStatus,
    SkillOutcome,
    SkillOutcomeError,
    dump_record,
)

logger = logging.getLogger(__name__)


class SkillOutcomeUpdater(TaskUpdater):
    """A `TaskUpdater` that puts the cumulative record on every status update.

    The record is restored from the stored task, so it survives an
    INPUT_REQUIRED round trip and is available in `AgentExecutor.cancel()`.

    Nothing is reported unless the card declares the extension and the client
    asked for it. Once a task has a record, later updates keep it current even
    if a follow-up request does not ask again.
    """

    def __init__(
        self,
        event_queue: EventQueue,
        context: RequestContext,
        card: AgentCard,
        **kwargs: Any,
    ) -> None:
        """Create an updater for the task in `context`.

        Args:
            event_queue: The queue passed to the agent executor.
            context: The request context passed to the agent executor.
            card: The Agent Card in effect when the task was created. Only its
                skills can be reported.
            **kwargs: Passed on to `TaskUpdater`.
        """
        if not context.task_id or not context.context_id:
            raise ValueError("the request context has no task id or context id")
        super().__init__(event_queue, context.task_id, context.context_id, **kwargs)
        self._skills = {skill.id for skill in card.skills}
        units = usage_units(card)
        self._units = units or {}
        task = context.current_task
        stored = None
        if task:
            try:
                stored = read_record(task)
            except SkillOutcomeError:
                # Report nothing rather than claim an incomplete record is
                # complete. Raising would make the task impossible to cancel.
                logger.exception("Task %s has a malformed record", task.id)
                units = None
        # Outcomes were valid when they were reported, so they are kept even if
        # the card has changed since. Dropping them would hide delivered work.
        if gone := {o.skill_id for o in stored or []} - self._skills:
            logger.warning("Reported skills no longer on the card: %s", sorted(gone))
        self._outcomes = {o.skill_id: o for o in stored or []}
        # Each skill's latest application, and the entry before it, so that a
        # retry changes only that application. A stored record holds only the
        # combined entry, so after a restart that counts as one application.
        self._latest = dict(self._outcomes)
        self._before: dict[str, SkillOutcome] = {}
        self._artifacts = {a.artifact_id for a in task.artifacts} if task else set()
        self.active = units is not None and (
            stored is not None or EXTENSION_URI in context.requested_extensions
        )

    @property
    def outcomes(self) -> list[SkillOutcome]:
        """The record so far, in the order skills were first recorded."""
        return list(self._outcomes.values())

    def new_task(self, message: Message) -> Task:
        """Create the initial task, with an empty record if reporting is active.

        Starting from this task lets `cancel()` report even if it is called
        before the first status update.
        """
        task = new_task_from_user_message(message)
        if self.active:
            now = _timestamp()
            task.status.timestamp.CopyFrom(now)
            record = dump_record(self.outcomes, now.ToJsonString())
            task.metadata.update({EXTENSION_URI: record})
        return task

    def record(
        self,
        skill_id: str,
        status: OutcomeStatus,
        artifact_ids: Iterable[str] = (),
        usage: Mapping[str, float] | None = None,
    ) -> None:
        """Record one application of a skill, adding to any earlier ones.

        It is sent with the next status update.
        """
        new = self._checked(skill_id, status, artifact_ids, usage)
        if old := self._outcomes.get(skill_id):
            self._before[skill_id] = old
        self._set_latest(skill_id, new)

    def retry(
        self,
        skill_id: str,
        status: OutcomeStatus,
        artifact_ids: Iterable[str] = (),
        usage: Mapping[str, float] | None = None,
    ) -> None:
        """Record another try at the work last recorded for a skill.

        The new status replaces that try's status, and usage is added to it.
        Pass only what this try used: nothing, if it just sent a saved result.
        """
        new = self._checked(skill_id, status, artifact_ids, usage)
        if not (last := self._latest.get(skill_id)):
            raise SkillOutcomeError(f"{skill_id}: nothing to retry")
        self._set_latest(skill_id, last.retried(new))

    def replace(
        self,
        skill_id: str,
        status: OutcomeStatus,
        artifact_ids: Iterable[str] = (),
        usage: Mapping[str, float] | None = None,
    ) -> None:
        """Overwrite a skill's entry with new totals.

        Use this to report progress within one application, such as PARTIAL
        now and COMPLETED later. Usage recorded before is dropped, so pass the
        total. For another try after a failure, use `retry()`.
        """
        new = self._checked(skill_id, status, artifact_ids, usage)
        self._before.pop(skill_id, None)
        self._set_latest(skill_id, new)

    async def add_artifact(
        self,
        parts: list[Part],
        artifact_id: str | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Add an artifact. Pass `artifact_id` to be able to link it to a skill."""
        await super().add_artifact(parts, artifact_id, *args, **kwargs)
        if artifact_id:
            self._artifacts.add(artifact_id)

    async def update_status(
        self,
        state: TaskState,
        message: Message | None = None,
        timestamp: str | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Publish a status update that carries the record.

        The record repeats the status timestamp. If something else changes the
        status later, the two differ, which shows that the record is stale.
        """
        if self.active:
            timestamp = _timestamp(timestamp).ToJsonString()
            record = dump_record(self.outcomes, timestamp)
            metadata = {**(metadata or {}), EXTENSION_URI: record}
        await super().update_status(state, message, timestamp, metadata, **kwargs)

    def _set_latest(self, skill_id: str, latest: SkillOutcome) -> None:
        self._latest[skill_id] = latest
        before = self._before.get(skill_id)
        self._outcomes[skill_id] = before.then(latest) if before else latest

    def _checked(
        self,
        skill_id: str,
        status: OutcomeStatus,
        artifact_ids: Iterable[str],
        usage: Mapping[str, float] | None,
    ) -> SkillOutcome:
        outcome = SkillOutcome(
            skill_id, status, tuple(dict.fromkeys(artifact_ids)), dict(usage or {})
        )
        if skill_id not in self._skills:
            raise SkillOutcomeError(f"{skill_id!r} is not on the Agent Card")
        # Without a declaration nothing is sent, so there are no units to check.
        if self._units and (extra := outcome.usage.keys() - self._units[skill_id]):
            raise SkillOutcomeError(f"{skill_id}: undeclared units {sorted(extra)}")
        if missing := set(outcome.artifact_ids) - self._artifacts:
            raise SkillOutcomeError(
                f"{skill_id}: not artifacts of this task: {sorted(missing)}"
            )
        return outcome


def _timestamp(value: str | None = None) -> Timestamp:
    """Return an ISO 8601 time, or the current time, as the SDK would store it."""
    stamp = Timestamp()
    stamp.FromDatetime(
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value
        else datetime.now(timezone.utc)
    )
    return stamp

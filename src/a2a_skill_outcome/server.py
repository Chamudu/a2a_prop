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
    Work,
    dump_record,
    parse_work,
    status_of,
    struct_get,
)

logger = logging.getLogger(__name__)

_RETRY_ORDER = (
    OutcomeStatus.FAILED,
    OutcomeStatus.PARTIAL,
    OutcomeStatus.NOT_ATTEMPTED,
)
_TERMINAL = {
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_REJECTED,
}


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
        # How many applications of each skill have each status, because a retry
        # cannot be worked out from the combined status alone.
        value = struct_get(task.metadata, EXTENSION_URI) if task and stored else None
        self._work = {o.skill_id: parse_work(value, o) for o in stored or []}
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
            state = TaskState.Name(task.status.state)
            record = dump_record(self.outcomes, now.ToJsonString(), state)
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
        work = self._work.setdefault(skill_id, {})
        old = self._outcomes.get(skill_id)
        if old and old.status is OutcomeStatus.NOT_ATTEMPTED:
            work.clear()  # Never an application, so running the skill supersedes it.
        self._add(new, work)

    def retry(
        self,
        skill_id: str,
        status: OutcomeStatus,
        artifact_ids: Iterable[str] = (),
        usage: Mapping[str, float] | None = None,
        *,
        was: OutcomeStatus | None = None,
    ) -> None:
        """Record another try at work that a skill has not completed.

        The new status replaces the status of one earlier application, and usage
        is added. Pass only what this try used: nothing, if it just sent a saved
        result. Retry only work that is unfinished: retrying work that already
        completed would hide another failure.

        `was` is the status the work had before. It matters only if the skill has
        both failed and partial work. By default, failed work is retried first.
        """
        new = self._checked(skill_id, status, artifact_ids, usage)
        work = self._work.get(skill_id, {})
        unfinished = [s for s in _RETRY_ORDER if work.get(s)]
        if was is None and unfinished:
            was = unfinished[0]
        if was not in unfinished:
            raise SkillOutcomeError(f"{skill_id}: nothing to retry")
        work[was] -= 1
        self._add(new, work)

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
        self._work[skill_id] = {status: 1}
        self._outcomes[skill_id] = new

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

        The record repeats the task state. If something else changes the state
        later, the two differ, which shows that the record is stale.
        """
        if self.active:
            timestamp = _timestamp(timestamp).ToJsonString()
            # No message can follow a terminal status, so nothing can be retried.
            work = None if state in _TERMINAL else self._work
            name = TaskState.Name(state)
            record = dump_record(self.outcomes, timestamp, name, work)
            metadata = {**(metadata or {}), EXTENSION_URI: record}
        await super().update_status(state, message, timestamp, metadata, **kwargs)

    def _add(self, new: SkillOutcome, work: Work) -> None:
        work[new.status] = work.get(new.status, 0) + 1
        if old := self._outcomes.get(new.skill_id):
            new = old.plus(new, status_of(work))
        self._outcomes[new.skill_id] = new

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

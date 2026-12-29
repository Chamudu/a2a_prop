"""Retries, and pricing work and success separately from the record alone."""

import json
from itertools import product
from pathlib import Path

import pytest
from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Part
from google.protobuf.json_format import MessageToDict
from jsonschema import validate
from test_end_to_end import published, stored, updater
from travel_agent import build_card, request

from a2a_skill_outcome import (
    EXTENSION_URI,
    OutcomeStatus,
    SkillOutcomeError,
    SkillOutcomeUpdater,
    declare,
    read_record,
)
from a2a_skill_outcome.record import dump_record

C, P, F, N = OutcomeStatus
SKILL = "flight-search"
V1 = Path(__file__).parents[1] / "v1"
VECTORS = json.loads((V1 / "vectors" / "retry.json").read_text())
CASES = {case["name"]: case for case in VECTORS["cases"]}


async def sent(u):
    """The record last sent by an updater, as it is stored with the task."""
    return MessageToDict((await published(u))[-1].metadata)[EXTENSION_URI]


async def next_message(u):
    """Pause the task, and return the updater for the message that resumes it."""
    await u.requires_input()
    return updater(task=stored(await sent(u)))


async def play(steps):
    u = updater()
    for step in steps:
        if step["op"] == "message":
            u = await next_message(u)
            continue
        method = u.record if step["op"] == "apply" else u.retry
        was = {"was": OutcomeStatus(step["was"])} if "was" in step else {}
        method(SKILL, OutcomeStatus(step["status"]), usage=step["usage"], **was)
    return u.outcomes[0]


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
async def test_retry_vectors(case):
    got = await play(case["steps"])
    assert {"status": got.status.value, "usage": got.usage} == case["result"]


@pytest.mark.parametrize(
    ("name", "price"),
    [
        ("work done, then the result is lost", 1.00),
        ("retry does the work again", 2.50),
        ("retry only sends the saved result", 1.50),
        ("fails before any work", 0.00),
    ],
)
async def test_work_and_success_can_be_priced_separately(name, price):
    """$1 for each search done, and $0.50 more if the skill completed."""
    outcome = await play(CASES[name]["steps"])
    assert outcome.usage.get("search", 0) * 1 + (outcome.status is C) * 0.5 == price


def test_a_fee_per_result_needs_its_own_unit():
    """A task has one status per skill, however many results it delivers."""
    card = build_card()
    del card.capabilities.extensions[:]
    declare(card, {SKILL: ["search", "result"]})
    u = updater(card)
    u.record(SKILL, C, usage={"search": 1, "result": 1})
    u.record(SKILL, F, usage={"search": 1})
    u.retry(SKILL, C, usage={"search": 1, "result": 1})
    (outcome,) = u.outcomes
    assert outcome.usage == {"search": 3, "result": 2}
    assert outcome.usage["search"] * 1 + outcome.usage["result"] * 0.5 == 4


async def test_retry_joins_artifacts():
    u = updater()
    await u.add_artifact([Part(text="x")], "draft")
    await u.add_artifact([Part(text="y")], "final")
    u.record(SKILL, F, ["draft"])
    u.retry(SKILL, C, ["final"])
    assert u.outcomes[0].artifact_ids == ("draft", "final")


def test_there_must_be_something_to_retry():
    with pytest.raises(SkillOutcomeError, match="nothing to retry"):
        updater().retry(SKILL, C)


def test_completed_work_cannot_be_retried():
    """It would be counted as another failure's success."""
    u = updater()
    u.record(SKILL, C)
    with pytest.raises(SkillOutcomeError, match="nothing to retry"):
        u.retry(SKILL, C)
    u.record(SKILL, F)
    with pytest.raises(SkillOutcomeError, match="nothing to retry"):
        u.retry(SKILL, C, was=P)
    assert u.outcomes[0].status is P


def test_a_retry_is_checked_like_any_outcome():
    u = updater()
    u.record(SKILL, F)
    with pytest.raises(SkillOutcomeError, match="undeclared units"):
        u.retry(SKILL, C, usage={"mile": 1})
    assert u.outcomes[0].status is F


def test_a_retry_after_replace_adds_to_the_new_totals():
    u = updater()
    u.record(SKILL, C, usage={"search": 1})
    u.record(SKILL, F, usage={"search": 1})
    u.replace(SKILL, F, usage={"search": 5})
    u.retry(SKILL, C, usage={"search": 1})
    assert (u.outcomes[0].status, u.outcomes[0].usage) == (C, {"search": 6})


def test_a_retry_can_follow_a_restored_record():
    first = updater()
    first.record(SKILL, F, usage={"search": 1})
    u = updater(task=stored(dump_record(first.outcomes)))
    u.retry(SKILL, C)
    assert (u.outcomes[0].status, u.outcomes[0].usage) == (C, {"search": 1})


async def test_a_new_message_never_changes_the_result():
    """Every history of 1 to 3 applications and 2 retries, paused at each point."""

    async def run(first, retries, pause=None):
        u = updater()
        for status in first:
            u.record(SKILL, status, usage={"search": 1})
        work = list(first)
        for i, (which, status) in enumerate(retries):
            if i == pause:
                u = await next_message(u)
            u.retry(SKILL, status, usage={"search": 1}, was=work[which])
            work[which] = status
        return u.outcomes[0], set(work)

    checked = 0
    for size in (1, 2, 3):
        for first in product((C, P, F), repeat=size):
            for retries in product(product(range(size), (C, P, F)), repeat=2):
                try:
                    outcome, work = await run(first, retries)
                except SkillOutcomeError:
                    continue  # It retries work that already completed.
                assert outcome.status is (work.pop() if len(work) == 1 else P)
                assert outcome.usage == {"search": size + 2}
                for pause in (0, 1):
                    assert (await run(first, retries, pause))[0] == outcome
                checked += 1
    assert checked > 1000


async def test_counts_are_sent_only_while_a_retry_is_possible():
    u = updater()
    for status in (F, C, F):
        u.record(SKILL, status, usage={"search": 1})
    u.record("book-hotel", F)
    await u.requires_input()
    record = await sent(u)
    # A skill applied once needs no counts, because its status says the same.
    assert record["work"] == {SKILL: {"completed": 1, "failed": 2}}
    validate(record, json.loads((V1 / "schema.json").read_text()))

    await u.complete()
    assert "work" not in await sent(u)


@pytest.mark.parametrize(
    "work",
    [
        None,
        "junk",
        {SKILL: "junk"},
        {SKILL: {"failed": "2"}},
        {SKILL: {"unheard_of": 2}},
        {SKILL: {}},
        {SKILL: {"completed": 1, "failed": 1}},  # Would be PARTIAL, not FAILED.
    ],
)
def test_counts_that_make_no_sense_are_ignored(work):
    record = {"skillOutcomes": [{"skillId": SKILL, "status": F.value}], "work": work}
    u = updater(task=stored(record))
    u.retry(SKILL, C)
    assert u.outcomes[0].status is C


class TwoFlights(AgentExecutor):
    """Both searches fail. After the user replies, only the second is retried."""

    def __init__(self, card):
        self.card = card

    async def execute(self, context, event_queue):
        u = SkillOutcomeUpdater(event_queue, context, self.card)
        if context.current_task:
            u.retry(SKILL, C, usage={"search": 1})
            await u.complete()
        else:
            await event_queue.enqueue_event(u.new_task(context.message))
            u.record(SKILL, F, usage={"search": 1})
            u.record(SKILL, F, usage={"search": 1})
            await u.requires_input()

    async def cancel(self, context, event_queue): ...


async def test_a_retry_in_a_later_message_does_not_hide_a_failure():
    card = build_card()
    handler = DefaultRequestHandler(TwoFlights(card), InMemoryTaskStore(), card)
    context = ServerCallContext(requested_extensions={EXTENSION_URI})
    task = await handler.on_message_send(request("Tokyo and Paris"), context)
    assert read_record(task)[0].status is F

    reply = request("yes, try Paris again", task.id, task.context_id)
    (outcome,) = read_record(await handler.on_message_send(reply, context))
    assert (outcome.status, outcome.usage) == (P, {"search": 3})

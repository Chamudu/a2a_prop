"""Retries, and pricing work and success separately from the record alone."""

import json
from pathlib import Path

import pytest
from a2a.types import Part
from test_end_to_end import stored, updater
from travel_agent import build_card

from a2a_skill_outcome import (
    OutcomeStatus,
    SkillOutcomeError,
    declare,
)
from a2a_skill_outcome.record import dump_record

C, P, F, N = OutcomeStatus
SKILL = "flight-search"
VECTORS = Path(__file__).parents[1] / "v1" / "vectors" / "retry.json"
CASES = {case["name"]: case for case in json.loads(VECTORS.read_text())["cases"]}


def play(steps):
    u = updater()
    for step in steps:
        method = u.record if step["op"] == "apply" else u.retry
        method(SKILL, OutcomeStatus(step["status"]), usage=step["usage"])
    return u.outcomes[0]


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
def test_retry_vectors(case):
    got = play(case["steps"])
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
def test_work_and_success_can_be_priced_separately(name, price):
    """$1 for each search done, and $0.50 more if the skill completed."""
    outcome = play(CASES[name]["steps"])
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

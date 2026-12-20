"""Shared test cases in v1/vectors, checked against this package and the schema.

Other implementations can load the same files.
"""

import json
from pathlib import Path

import jsonschema
import pytest
from a2a.types import AgentCard, AgentSkill, Task

from a2a_skill_outcome import (
    EXTENSION_URI,
    OutcomeStatus,
    SkillOutcome,
    SkillOutcomeError,
    declare,
    meter,
    read_record,
)

V1 = Path(__file__).parents[1] / "v1"
SCHEMA = json.loads((V1 / "schema.json").read_text())


def load(name):
    return json.loads((V1 / "vectors" / f"{name}.json").read_text())


def ids(cases):
    return [c.get("name") or "+".join(s[21:] for s in c["applications"]) for c in cases]


def test_vectors_use_the_package_uri():
    assert load("records")["uri"] == EXTENSION_URI


RECORDS = load("records")["cases"]


@pytest.mark.parametrize("case", RECORDS, ids=ids(RECORDS))
def test_record(case):
    task = Task()
    task.metadata.update({EXTENSION_URI: case["value"]})
    if case["valid"]:
        record = read_record(task)
        assert [o.skill_id for o in record] == [
            e["skillId"] for e in case["value"]["skillOutcomes"]
        ]
    else:
        with pytest.raises(SkillOutcomeError):
            read_record(task)


SCHEMA_ONLY = {"same skillId twice", "same unit twice"}


@pytest.mark.parametrize("case", RECORDS, ids=ids(RECORDS))
def test_schema_agrees_with_records(case):
    """The schema accepts what the code accepts, except rules it cannot express."""
    errors = list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(case["value"]))
    expected = case["valid"] or case["name"] in SCHEMA_ONLY
    assert (not errors) == expected, errors


MERGE = load("merge")["cases"]


@pytest.mark.parametrize("case", MERGE, ids=ids(MERGE))
def test_merge(case):
    applications = [SkillOutcome("s", OutcomeStatus(s)) for s in case["applications"]]
    merged = applications[0]
    for later in applications[1:]:
        merged = merged.then(later)
    assert merged.status.value == case["result"]


def card_from(vector):
    card = AgentCard(
        skills=[AgentSkill(id=s, name=s) for s in vector["card"]["skills"]]
    )
    declare(card, vector["card"]["usageUnits"])
    return card


METER = load("meter")


@pytest.mark.parametrize("case", METER["cases"], ids=ids(METER["cases"]))
def test_meter(case):
    record = None
    if case["record"] is not None:
        task = Task()
        task.metadata.update({EXTENSION_URI: case["record"]})
        record = read_record(task)
    got = [
        {
            "skillId": r.skill_id,
            "claim": r.claim.status.value if r.claim else None,
            "unverifiable": list(r.unverifiable),
        }
        for r in meter(card_from(METER), record)
    ]
    assert got == case["readings"]


UNITS = load("units")["cases"]


@pytest.mark.parametrize("case", UNITS, ids=ids(UNITS))
def test_units(case):
    card = AgentCard(skills=[AgentSkill(id="s", name="s")])
    params = {"usageUnits": {"s": case["units"]}}
    schema = {**SCHEMA, "$ref": "#/$defs/params"}
    assert jsonschema.Draft202012Validator(schema).is_valid(params) == case["valid"]
    if case["valid"]:
        declare(card, {"s": case["units"]})
    else:
        with pytest.raises(SkillOutcomeError):
            declare(card, {"s": case["units"]})

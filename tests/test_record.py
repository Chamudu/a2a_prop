import pytest
from a2a.types import Task
from travel_agent import build_card

from a2a_skill_outcome import (
    EXTENSION_URI,
    OutcomeStatus,
    SkillOutcome,
    SkillOutcomeError,
    declare,
    meter,
    read_record,
    usage_units,
)
from a2a_skill_outcome.record import dump_record, parse_record

C, P, F, N = OutcomeStatus


@pytest.mark.parametrize(
    ("first", "second", "result"),
    [
        (C, C, C),
        (C, F, P),
        (F, C, P),
        (P, C, P),
        (F, F, F),
        (N, C, C),
        (N, F, F),
        (C, N, P),
        (F, N, F),
        (N, N, N),
    ],
)
def test_status_of_repeated_applications(first, second, result):
    assert SkillOutcome("s", first).then(SkillOutcome("s", second)).status is result


def test_repeated_applications_sum_usage_and_join_artifacts():
    merged = SkillOutcome("s", C, ("a",), {"page": 2}).then(
        SkillOutcome("s", C, ("a", "b"), {"page": 3, "call": 1})
    )
    assert merged == SkillOutcome("s", C, ("a", "b"), {"page": 5, "call": 1})


def test_wire_format_matches_draft_example_and_round_trips():
    outcomes = [
        SkillOutcome("flight-search", C, ("artifact-flights",), {"search": 1}),
        SkillOutcome("book-hotel", F),
    ]
    wire = dump_record(outcomes)
    assert wire == {
        "skillOutcomes": [
            {
                "skillId": "flight-search",
                "status": "SKILL_OUTCOME_STATUS_COMPLETED",
                "artifactIds": ["artifact-flights"],
                "usageQuantities": [{"unit": "search", "quantity": 1}],
            },
            {"skillId": "book-hotel", "status": "SKILL_OUTCOME_STATUS_FAILED"},
        ]
    }
    assert parse_record(wire) == outcomes


OK = {"skillId": "s", "status": C.value}


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        {"skillOutcomes": "x"},
        {"skillOutcomes": ["x"]},
        {"skillOutcomes": [OK, OK]},
        {"skillOutcomes": [{"status": C.value}]},
        {"skillOutcomes": [{**OK, "skillId": 1}]},
        {"skillOutcomes": [{**OK, "status": "COMPLETED"}]},
        {"skillOutcomes": [{**OK, "status": []}]},
        {"skillOutcomes": [{**OK, "artifactIds": [1]}]},
        {"skillOutcomes": [{**OK, "usageQuantities": [{"unit": "u"}]}]},
        {"skillOutcomes": [{**OK, "usageQuantities": [{"unit": "u", "quantity": -1}]}]},
        {
            "skillOutcomes": [
                {**OK, "usageQuantities": [{"unit": "u", "quantity": True}]}
            ]
        },
        {
            "skillOutcomes": [
                {**OK, "usageQuantities": [{"unit": "u", "quantity": float("nan")}]}
            ]
        },
        {
            "skillOutcomes": [
                {**OK, "usageQuantities": [{"unit": "u", "quantity": 1}] * 2}
            ]
        },
    ],
)
def test_malformed_records_are_rejected(value):
    with pytest.raises(SkillOutcomeError):
        parse_record(value)


def test_meter_keeps_unknown_apart_from_not_attempted():
    readings = {
        r.skill_id: r
        for r in meter(
            build_card(),
            [
                SkillOutcome("flight-search", C, (), {"search": 1, "mile": 9}),
                SkillOutcome("book-hotel", N),
                SkillOutcome("removed-skill", C),
            ],
        )
    }
    assert readings["book-hotel"].claim.status is N
    assert readings["currency-convert"].claim is None
    assert readings["flight-search"].unverifiable == ("unit 'mile' is not declared",)
    assert readings["removed-skill"].unverifiable == ("skill is not on the card",)


def test_meter_without_a_record_knows_nothing():
    assert all(r.claim is None for r in meter(build_card(), None))


@pytest.mark.parametrize(
    "units",
    [
        {"nope": ["x"]},
        {"flight-search": ["Search"]},
        {"flight-search": ["status"]},
        {"flight-search": "search"},
        {"flight-search": [3]},
    ],
)
def test_declare_rejects_bad_units(units):
    card = build_card()
    del card.capabilities.extensions[:]
    with pytest.raises(SkillOutcomeError):
        declare(card, units)


def test_declared_units_are_readable():
    assert usage_units(build_card()) == {
        "flight-search": {"search"},
        "book-hotel": {"booking"},
        "currency-convert": frozenset(),
    }


@pytest.mark.parametrize("units", [3, {"flight-search": 3}, {"flight-search": [3]}])
def test_malformed_units_on_a_peer_card_are_ignored(units):
    card = build_card()
    card.capabilities.extensions[0].params.update({"usageUnits": units})
    assert usage_units(card)["flight-search"] == frozenset()


NAN, INF = float("nan"), float("inf")


@pytest.mark.parametrize("bad", [NAN, INF])
def test_non_json_numbers_elsewhere_in_metadata_do_no_harm(bad):
    task = Task()
    task.metadata.update({EXTENSION_URI: {"skillOutcomes": [OK]}, "other": bad})
    assert read_record(Task.FromString(task.SerializeToString()))[0].skill_id == "s"


@pytest.mark.parametrize("bad", [NAN, INF])
def test_non_json_numbers_in_the_record_reject_only_the_record(bad):
    usage = [{"unit": "u", "quantity": bad}]
    task = Task()
    task.metadata.update(
        {EXTENSION_URI: {"skillOutcomes": [{**OK, "usageQuantities": usage}]}}
    )
    with pytest.raises(SkillOutcomeError):
        read_record(task)


def test_non_json_numbers_on_a_peer_card_are_ignored():
    card = build_card()
    card.capabilities.extensions[0].params.update({"other": NAN})
    assert usage_units(card)["flight-search"] == {"search"}
    card.capabilities.extensions[0].params.update({"usageUnits": {"x": NAN}})
    assert usage_units(card)["flight-search"] == frozenset()

"""Property-based tests: random input, checked against the draft's rules."""

from a2a.types import AgentCard, AgentExtension, Task
from google.protobuf.struct_pb2 import Struct
from hypothesis import given
from hypothesis import strategies as st
from travel_agent import build_card

from a2a_skill_outcome import (
    EXTENSION_URI,
    OutcomeStatus,
    SkillOutcome,
    SkillOutcomeError,
    meter,
    read_record,
    usage_units,
)
from a2a_skill_outcome.record import dump_record, parse_record

keys = st.sampled_from(
    "skillOutcomes skillId status artifactIds usageQuantities unit quantity "
    "flight-search".split()
)
leaves = (
    st.none()
    | st.booleans()
    | st.floats()
    | st.text(max_size=5)
    | st.sampled_from([s.value for s in OutcomeStatus])
)
values = st.recursive(
    leaves,
    lambda c: st.lists(c, max_size=3) | st.dictionaries(keys, c, max_size=5),
    max_leaves=20,
)
amounts = st.integers(0, 10**6)
outcomes = st.builds(
    SkillOutcome,
    skill_id=st.just("s"),
    status=st.sampled_from(OutcomeStatus),
    artifact_ids=st.lists(st.text(max_size=3), unique=True, max_size=3).map(tuple),
    usage=st.dictionaries(st.sampled_from(["page", "call"]), amounts),
)


@given(values)
def test_any_metadata_is_parsed_or_rejected_cleanly(value):
    task = Task()
    task.metadata.update({EXTENSION_URI: value})
    try:
        record = read_record(task)
    except SkillOutcomeError:
        return
    assert len({o.skill_id for o in record}) == len(record)
    assert all(q >= 0 for o in record for q in o.usage.values())
    meter(build_card(), record)


@given(values)
def test_any_declared_units_are_read_without_errors(value):
    card = AgentCard(skills=build_card().skills)
    extension = AgentExtension(uri=EXTENSION_URI)
    extension.params.update({"usageUnits": value})
    card.capabilities.extensions.append(extension)
    assert usage_units(card).keys() == {s.id for s in card.skills}


@given(st.binary(max_size=200))
def test_random_bytes_as_metadata(data):
    struct = Struct()
    try:
        struct.fields[EXTENSION_URI].ParseFromString(data)
    except Exception:
        return
    try:
        read_record(Task(metadata=struct))
    except SkillOutcomeError:
        pass


any_outcome = st.builds(
    SkillOutcome,
    st.text(min_size=1),
    st.sampled_from(OutcomeStatus),
    usage=st.dictionaries(st.text(), st.floats(0, allow_infinity=False)),
)


@given(st.lists(any_outcome, unique_by=lambda o: o.skill_id))
def test_round_trip_through_protobuf(record):
    task = Task()
    task.metadata.update({EXTENSION_URI: dump_record(record)})
    assert read_record(Task.FromString(task.SerializeToString())) == record
    assert parse_record(dump_record(record)) == record


@given(st.lists(outcomes, min_size=1))
def test_merging_follows_the_draft(applications):
    merged = applications[0]
    for later in applications[1:]:
        merged = merged.then(later)
    started = [
        a.status for a in applications if a.status is not OutcomeStatus.NOT_ATTEMPTED
    ]
    if merged.status is OutcomeStatus.COMPLETED:
        assert set(started) == {OutcomeStatus.COMPLETED}
    assert (merged.status is OutcomeStatus.NOT_ATTEMPTED) == (not started)
    for unit in ("page", "call"):
        total = sum(a.usage.get(unit, 0) for a in applications)
        assert merged.usage.get(unit, 0) == total

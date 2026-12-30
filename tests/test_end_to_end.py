"""Runs the demo agent through the real SDK client and server."""

import asyncio

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import (
    CancelTaskRequest,
    GetTaskRequest,
    ListTasksRequest,
    Part,
    Task,
    TaskState,
)
from travel_agent import build_app, build_card, opt_in, request

from a2a_skill_outcome import (
    EXTENSION_URI,
    OutcomeStatus,
    SkillOutcomeError,
    SkillOutcomeUpdater,
    declare,
    is_stale,
    read_record,
)

C, P, F, N = OutcomeStatus


@pytest.fixture(params=["JSONRPC", "HTTP+JSON"])
async def connect(request):
    card = build_card()
    transport = httpx.ASGITransport(app=build_app(card))
    async with httpx.AsyncClient(transport=transport) as http:

        async def make(streaming=True):
            return await create_client(
                card,
                ClientConfig(
                    httpx_client=http,
                    streaming=streaming,
                    supported_protocol_bindings=[request.param],
                ),
            )

        yield make


async def send(client, req, context=None):
    return [e async for e in client.send_message(req, context=context)]


def statuses(source):
    return {o.skill_id: o.status for o in read_record(source)}


async def test_failed_task_still_reports_the_completed_skill(connect):
    client = await connect()
    events = await send(client, request("hotel full"), opt_in())
    last = events[-1]
    assert last.status_update.status.state == TaskState.TASK_STATE_FAILED
    assert statuses(last) == {"flight-search": C, "book-hotel": F}

    # Cumulative: the stored task holds the same record as the last event.
    task = await client.get_task(GetTaskRequest(id=last.status_update.task_id))
    assert read_record(task) == read_record(last)
    assert read_record(task)[0].usage == {"search": 1}


async def test_blocking_response_carries_the_record(connect):
    events = await send(await connect(streaming=False), request("go"), opt_in())
    assert statuses(events[-1].task) == {"flight-search": C, "book-hotel": C}


async def test_nothing_is_reported_unless_the_client_opts_in(connect):
    events = await send(await connect(), request("go"))
    assert events[-1].status_update.status.state == TaskState.TASK_STATE_COMPLETED
    assert all(read_record(e) is None for e in events)


async def test_record_survives_input_required_without_a_second_opt_in(connect):
    client = await connect()
    paused = (await send(client, request("ask which hotel"), opt_in()))[-1]
    update = paused.status_update
    assert update.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert statuses(paused) == {"flight-search": C, "book-hotel": N}

    done = (await send(client, request("that", update.task_id, update.context_id)))[-1]
    assert done.status_update.status.state == TaskState.TASK_STATE_COMPLETED
    assert statuses(done) == {"flight-search": C, "book-hotel": C}


async def test_canceled_task_keeps_the_record(connect):
    client = await connect()
    paused = (await send(client, request("ask which hotel"), opt_in()))[-1]
    task = await client.cancel_task(CancelTaskRequest(id=paused.status_update.task_id))
    assert task.status.state == TaskState.TASK_STATE_CANCELED
    assert statuses(task) == {"flight-search": C, "book-hotel": N}


async def test_crash_leaves_the_last_record_marked_stale(connect):
    """The SDK writes FAILED itself if the executor raises, without a record."""
    client = await connect()
    events = []
    with pytest.raises(Exception):  # noqa: B017
        async for event in client.send_message(request("crash"), context=opt_in()):
            events.append(event)
    task_id = next(
        e.status_update.task_id for e in events if e.HasField("status_update")
    )
    task = await client.get_task(GetTaskRequest(id=task_id))
    assert task.status.state == TaskState.TASK_STATE_FAILED
    # The stored task still has the last record the agent published. The flight
    # search was delivered, but nothing is known about the hotel.
    assert statuses(task) == {"flight-search": C}
    assert is_stale(task) is True


@pytest.mark.parametrize("text", ["go", "hotel full", "which hotel"])
async def test_a_record_the_agent_sent_with_the_status_is_not_stale(connect, text):
    client = await connect()
    last = (await send(client, request(text), opt_in()))[-1]
    task = await client.get_task(GetTaskRequest(id=last.status_update.task_id))
    assert is_stale(task) is False


async def test_a_crash_before_any_status_is_stale_too():
    task = updater().new_task(request("hi", "t", "c").message)
    assert is_stale(task) is False
    task.status.state = TaskState.TASK_STATE_FAILED
    assert is_stale(task) is True


@pytest.mark.parametrize("state", ["SUBMITTED", "WORKING", "INPUT_REQUIRED"])
def test_a_crash_at_the_same_moment_is_still_noticed(state):
    """The time of the record can equal the time of the crash."""
    at = "2026-12-29T04:30:00Z"
    record = {"skillOutcomes": [], "recordedAt": at, "taskState": f"TASK_STATE_{state}"}
    task = stored(record)
    task.status.state = TaskState.TASK_STATE_FAILED
    task.status.timestamp.FromJsonString(at)
    assert is_stale(task) is True


async def test_a_timestamp_the_agent_passes_is_used():
    u = updater()
    at = "2026-12-22T10:00:00+05:30"
    await u.update_status(TaskState.TASK_STATE_WORKING, timestamp=at)
    (event,) = await published(u)
    assert event.status.timestamp.ToJsonString() == "2026-12-22T04:30:00Z"
    assert event.metadata[EXTENSION_URI]["recordedAt"] == "2026-12-22T04:30:00Z"


@pytest.mark.parametrize("state", [None, "TASK_STATE_UNHEARD_OF", 2])
def test_staleness_is_unknown_without_a_known_state(state):
    task = stored({"skillOutcomes": [], "taskState": state})
    task.status.state = TaskState.TASK_STATE_FAILED
    assert is_stale(task) is None
    assert read_record(task) == []


def test_staleness_is_unknown_without_a_record():
    assert is_stale(Task()) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [("slow start", {}), ("slow booking", {"flight-search": C})],
)
async def test_cancel_while_running_reports_everything_done(connect, text, expected):
    """Neither case has published its latest outcomes in a status update."""
    client = await connect()
    # In-process SSE is buffered, so poll for the task instead of the stream.
    running = asyncio.create_task(send(client, request(text), opt_in()))
    for _ in range(200):
        await asyncio.sleep(0.01)
        tasks = (await client.list_tasks(ListTasksRequest())).tasks
        if tasks:
            break
    await asyncio.sleep(0.05)
    task = await client.cancel_task(CancelTaskRequest(id=tasks[0].id))
    running.cancel()
    assert task.status.state == TaskState.TASK_STATE_CANCELED
    assert statuses(task) == expected


def updater(card=None, task=None):
    context = RequestContext(
        ServerCallContext(requested_extensions={EXTENSION_URI}),
        request("hi", task.id, task.context_id) if task else request("hi"),
        task_id=task.id if task else None,
        context_id=task.context_id if task else None,
        task=task,
    )
    return SkillOutcomeUpdater(EventQueue(), context, card or build_card())


async def test_updater_enforces_the_draft_rules():
    u = updater()
    with pytest.raises(SkillOutcomeError, match="not on the Agent Card"):
        u.record("internal-skill", C)
    with pytest.raises(SkillOutcomeError, match="undeclared units"):
        u.record("flight-search", C, usage={"mile": 1})
    with pytest.raises(SkillOutcomeError, match="not artifacts of this task"):
        u.record("flight-search", C, ["elsewhere"])
    assert u.outcomes == []


async def test_record_accumulates_and_replace_overwrites():
    u = updater()
    await u.add_artifact([Part(text="x")], "a")
    u.record("flight-search", P, usage={"search": 1})
    u.record("flight-search", C, ["a"], {"search": 2})
    assert (u.outcomes[0].status, u.outcomes[0].usage) == (P, {"search": 3})
    u.replace("flight-search", C, ["a"], {"search": 3})
    assert (u.outcomes[0].status, u.outcomes[0].usage) == (C, {"search": 3})


def test_inactive_when_the_card_does_not_declare_it():
    card = build_card()
    del card.capabilities.extensions[:]
    assert updater(card).active is False


def stored(record):
    task = Task(id="t", context_id="c")
    task.metadata.update({EXTENSION_URI: record})
    return task


def test_outcome_of_a_since_removed_skill_is_kept():
    record = {"skillOutcomes": [{"skillId": "old-skill", "status": C.value}]}
    u = updater(task=stored(record))
    assert [o.skill_id for o in u.outcomes] == ["old-skill"]
    with pytest.raises(SkillOutcomeError):
        u.record("old-skill", C)


def test_malformed_stored_record_does_not_block_the_task():
    u = updater(task=stored("junk"))
    assert (u.active, u.outcomes) == (False, [])


async def published(updater):
    """Return the events an updater has queued."""
    events = []
    while not updater.event_queue.queue.empty():
        events.append(await updater.event_queue.dequeue_event())
    return events


async def test_other_metadata_is_kept():
    u = updater()
    await u.update_status(TaskState.TASK_STATE_WORKING, metadata={"mine": 1})
    (event,) = await published(u)
    assert event.metadata["mine"] == 1
    assert read_record(event) == []


async def test_new_task_starts_with_an_empty_record_only_if_active():
    message = request("hi", "t", "c").message
    assert read_record(updater().new_task(message)) == []
    card = build_card()
    del card.capabilities.extensions[:]
    assert read_record(updater(card).new_task(message)) is None


async def test_artifacts_of_the_stored_task_can_be_linked():
    task = stored({"skillOutcomes": []})
    task.artifacts.add(artifact_id="earlier")
    u = updater(task=task)
    u.record("flight-search", C, ["earlier"])
    assert u.outcomes[0].artifact_ids == ("earlier",)


async def test_parameters_added_by_a_later_sdk_are_passed_on(monkeypatch):
    seen = {}

    async def update_status(self, state, message, timestamp, metadata, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(TaskUpdater, "update_status", update_status)
    await updater().update_status(TaskState.TASK_STATE_WORKING, brand_new=1)
    assert seen == {"brand_new": 1}


def test_outcomes_cannot_be_declared_twice():
    with pytest.raises(SkillOutcomeError, match="already"):
        declare(build_card())


def test_metadata_without_a_record():
    task = Task()
    task.metadata.update({"mine": 1})
    assert read_record(task) is None

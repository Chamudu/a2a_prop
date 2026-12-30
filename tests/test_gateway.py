"""The metering gateway in front of the demo agent, with real SDK clients."""

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.types import AgentCard, GetTaskRequest, ListTasksRequest, TaskState
from google.protobuf.json_format import MessageToDict
from starlette.responses import JSONResponse
from travel_agent import build_app, build_card, request

from a2a_skill_outcome import EXTENSION_URI, OutcomeStatus, SkillOutcome
from a2a_skill_outcome.record import dump_record

sys.path.insert(0, str(Path(__file__).parents[1] / "interop"))
from gateway import build_gateway


@pytest.fixture
def next_card():
    """Append a card that the agent switches to when its next request arrives."""
    return []


@pytest.fixture(params=["JSONRPC", "HTTP+JSON"])
async def gateway(request, next_card):
    card = build_card()
    inner, live = build_app(card), [card]

    async def app(scope, receive, send):
        if scope["path"].endswith("agent-card.json"):
            answer = JSONResponse(MessageToDict(live[0]))
            await answer(scope, receive, send)
            return
        live[:] = next_card or live
        await inner(scope, receive, send)

    agent = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=agent, base_url="http://agent") as upstream:
        app = build_gateway("http://agent", upstream)
        front = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=front, base_url="http://agent") as http:

            async def client(streaming):
                return await create_client(
                    card,
                    ClientConfig(
                        httpx_client=http,
                        streaming=streaming,
                        supported_protocol_bindings=[request.param],
                    ),
                )

            yield client, app.state.ledger, http


async def run(client, text):
    return [e async for e in client.send_message(request(text))][-1]


async def test_gateway_meters_clients_that_did_not_opt_in(gateway):
    make, _, http = gateway
    for streaming, text in [(True, "hotel full"), (False, "go"), (True, "go")]:
        await run(await make(streaming), text)
    totals = (await http.get("/_ledger")).json()
    assert totals["tasks"] == 3
    assert totals["usage"] == {
        "flight-search": {"COMPLETED": {"search": 3}},
        "book-hotel": {"COMPLETED": {"booking": 2}},
    }
    assert totals["unverifiable"] == []


async def test_reading_a_task_again_does_not_count_it_twice(gateway):
    make, _, http = gateway
    client = await make(False)
    last = await run(client, "go")
    for _ in range(3):
        await client.get_task(GetTaskRequest(id=last.task.id))
    totals = (await http.get("/_ledger")).json()
    assert totals["usage"]["flight-search"]["COMPLETED"] == {"search": 1}


async def ledger_of(http):
    return (await http.get("/_ledger")).json()


async def test_paused_task_is_counted_once_it_ends(gateway):
    make, _, http = gateway
    client = await make(True)
    paused = (await run(client, "ask which hotel")).status_update
    totals = await ledger_of(http)
    assert (totals["tasks"], totals["openTasks"], totals["usage"]) == (0, 1, {})
    last = [
        e
        async for e in client.send_message(
            request("that", paused.task_id, paused.context_id)
        )
    ][-1]
    assert last.status_update.task_id == paused.task_id
    totals = await ledger_of(http)
    assert (totals["tasks"], totals["openTasks"]) == (1, 0)
    assert totals["usage"] == {
        "flight-search": {"COMPLETED": {"search": 1}},
        "book-hotel": {"COMPLETED": {"booking": 1}},
    }


def without(skill_id):
    card = AgentCard()
    card.CopyFrom(build_card())
    kept = [s for s in card.skills if s.id != skill_id]
    del card.skills[:]
    card.skills.extend(kept)
    return card


@pytest.mark.parametrize("streaming", [True, False])
async def test_a_card_change_mid_task_is_metered_against_the_start_card(
    gateway, next_card, streaming
):
    make, _, http = gateway
    next_card.append(without("flight-search"))
    await run(await make(streaming), "go")
    totals = await ledger_of(http)
    assert totals["unverifiable"] == []
    assert totals["usage"]["flight-search"] == {"COMPLETED": {"search": 1}}
    # A task that starts after the change is checked against the new card.
    await run(await make(streaming), "go")
    assert [f["skill"] for f in (await ledger_of(http))["unverifiable"]] == [
        "flight-search"
    ]


async def test_a_client_that_never_comes_back_is_still_metered(gateway):
    make, _, http = gateway
    req = request("pause then go")
    req.configuration.return_immediately = True
    first = [e async for e in (await make(False)).send_message(req)][-1]
    assert first.task.status.state == TaskState.TASK_STATE_SUBMITTED
    assert (await ledger_of(http))["openTasks"] == 1
    for _ in range(100):
        await asyncio.sleep(0.02)
        if not (totals := await ledger_of(http))["openTasks"]:
            break
    assert totals["usage"]["book-hotel"] == {"COMPLETED": {"booking": 1}}


async def test_a_crash_is_counted_and_marked_stale(gateway):
    make, _, http = gateway
    with pytest.raises(Exception):  # noqa: B017
        await run(await make(True), "crash")
    totals = await ledger_of(http)
    assert totals["usage"] == {"flight-search": {"COMPLETED": {"search": 1}}}
    assert (totals["tasks"], len(totals["stale"])) == (1, 1)
    assert totals["staleUnknown"] == []


async def test_known_gap_a_crash_in_a_blocking_call_is_not_seen(gateway):
    """The error reply has no task ID, so the gateway cannot ask about the task."""
    make, _, http = gateway
    with pytest.raises(Exception):  # noqa: B017
        await run(await make(False), "crash")
    totals = await ledger_of(http)
    assert (totals["tasks"], totals["openTasks"]) == (0, 0)


SEARCH = SkillOutcome("flight-search", OutcomeStatus.COMPLETED, (), {"search": 1})
HOTEL = SkillOutcome("book-hotel", OutcomeStatus.COMPLETED, (), {"booking": 1})


def task_json(state, outcomes=None, task_id="t"):
    task = {"id": task_id, "contextId": "c", "status": {"state": f"TASK_STATE_{state}"}}
    if outcomes is not None:
        task["metadata"] = {EXTENSION_URI: dump_record(outcomes)}
    return task


async def replay(*bodies):
    """Send responses through the gateway, as a scripted agent."""
    answers = iter(bodies)

    def agent(req):
        if req.url.path.endswith("agent-card.json"):
            return httpx.Response(200, json=MessageToDict(build_card()))
        return httpx.Response(200, json=next(answers, {}))

    transport = httpx.MockTransport(agent)
    async with httpx.AsyncClient(transport=transport) as upstream:
        front = httpx.ASGITransport(app=build_gateway("http://agent", upstream))
        async with httpx.AsyncClient(transport=front, base_url="http://gw") as http:
            for _ in bodies:
                await http.post("/rpc", json={})
            return await ledger_of(http)


async def test_a_late_older_event_does_not_replace_the_final_record():
    totals = await replay(
        {"task": task_json("COMPLETED", [SEARCH, HOTEL])},
        {"task": task_json("WORKING", [SEARCH])},
    )
    assert set(totals["usage"]) == {"flight-search", "book-hotel"}


async def test_a_task_without_a_record_is_listed_as_unreported():
    totals = await replay({"task": task_json("COMPLETED")})
    assert (totals["tasks"], totals["unreported"]) == (1, ["t"])


async def test_an_end_without_a_record_keeps_the_last_one_as_stale():
    totals = await replay(
        {"task": task_json("WORKING", [SEARCH])}, {"task": task_json("FAILED")}
    )
    assert totals["usage"] == {"flight-search": {"COMPLETED": {"search": 1}}}
    assert (totals["stale"], totals["unreported"]) == (["t"], [])


async def test_an_ended_task_whose_record_has_no_state_is_listed_as_unknown():
    """Agents on an older version do not send `taskState`."""
    old, new = task_json("FAILED", [SEARCH], "old"), task_json("FAILED", [], "new")
    new["metadata"][EXTENSION_URI]["taskState"] = "TASK_STATE_FAILED"
    no_record = task_json("FAILED", task_id="none")
    totals = await replay({"tasks": [old, new, no_record]})
    assert (totals["staleUnknown"], totals["stale"]) == (["old"], [])
    assert totals["usage"] == {"flight-search": {"COMPLETED": {"search": 1}}}


@pytest.mark.parametrize("crashed", [True, False])
async def test_reading_a_task_again_does_not_make_a_known_end_unknown(crashed):
    task = task_json("FAILED", [SEARCH])
    end = {"taskId": "t", "contextId": "c", "status": task["status"]}
    if not crashed:
        end["metadata"] = task["metadata"]
    totals = await replay(
        {"task": task_json("WORKING", [SEARCH])}, {"statusUpdate": end}, {"task": task}
    )
    assert (totals["stale"], totals["staleUnknown"]) == (["t"] if crashed else [], [])


async def test_records_in_a_task_list_are_read(gateway):
    make, _, http = gateway
    await run(await make(False), "go")
    client = await make(False)
    assert len((await client.list_tasks(ListTasksRequest())).tasks) == 1
    assert (await ledger_of(http))["usage"]["flight-search"] == {
        "COMPLETED": {"search": 1}
    }
    totals = await replay(
        {"tasks": [task_json("COMPLETED", [SEARCH], i) for i in ("a", "b")]}
    )
    assert totals["usage"] == {"flight-search": {"COMPLETED": {"search": 2}}}


async def test_an_absurd_quantity_is_flagged_not_counted():
    huge = SkillOutcome("flight-search", OutcomeStatus.COMPLETED, (), {"search": 1e308})
    totals = await replay(
        {"task": task_json("COMPLETED", [huge], "a")},
        {"task": task_json("COMPLETED", [huge, HOTEL], "b")},
    )
    assert totals["usage"] == {"book-hotel": {"COMPLETED": {"booking": 1}}}
    assert [f["why"] for f in totals["unverifiable"]] == [
        ["'search' is over the limit"]
    ] * 2


async def test_a_malformed_record_is_rejected_alone():
    bad = task_json("COMPLETED", [SEARCH])
    bad["metadata"][EXTENSION_URI] = "junk"
    totals = await replay({"task": bad}, {"task": task_json("COMPLETED", [HOTEL], "b")})
    assert (totals["rejectedRecords"], totals["unreported"]) == (1, ["t"])
    assert set(totals["usage"]) == {"book-hotel"}


async def test_work_and_success_can_be_priced_from_the_totals():
    """$1 for each search done, and $0.50 for each task where the skill completed."""
    done, failed = OutcomeStatus.COMPLETED, OutcomeStatus.FAILED
    records = [
        SkillOutcome("flight-search", failed, (), {"search": 1}),  # 1.00
        SkillOutcome("flight-search", done, (), {"search": 2}),  # 2.50
        SkillOutcome("flight-search", done),  # 0.50, a saved result in a new task
        SkillOutcome("flight-search", failed),  # 0.00
    ]
    totals = await replay(
        *({"task": task_json("COMPLETED", [r], str(i))} for i, r in enumerate(records))
    )
    searches = sum(u["search"] for u in totals["usage"]["flight-search"].values())
    completed = totals["outcomes"]["flight-search"]["COMPLETED"]
    assert (searches, completed, searches * 1 + completed * 0.5) == (3, 2, 4)

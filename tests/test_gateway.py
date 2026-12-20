"""The metering gateway in front of the demo agent, with real SDK clients."""

import sys
from pathlib import Path

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.types import GetTaskRequest
from travel_agent import build_app, build_card, request

sys.path.insert(0, str(Path(__file__).parents[1] / "interop"))
from gateway import build_gateway


@pytest.fixture(params=["JSONRPC", "HTTP+JSON"])
async def gateway(request):
    card = build_card()
    agent = httpx.ASGITransport(app=build_app(card))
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


async def test_paused_task_is_replaced_when_it_resumes(gateway):
    make, _, http = gateway
    client = await make(True)
    paused = (await run(client, "ask which hotel")).status_update
    assert (await http.get("/_ledger")).json()["usage"] == {
        "flight-search": {"COMPLETED": {"search": 1}}
    }
    last = [
        e
        async for e in client.send_message(
            request("that", paused.task_id, paused.context_id)
        )
    ][-1]
    assert last.status_update.task_id == paused.task_id
    totals = (await http.get("/_ledger")).json()
    assert totals["tasks"] == 1
    assert totals["usage"]["book-hotel"] == {"COMPLETED": {"booking": 1}}


async def test_a_card_change_mid_task_is_metered_against_the_start_card(gateway):
    make, ledger, http = gateway
    client = await make(True)
    paused = (await run(client, "ask which hotel")).status_update
    async for _ in client.send_message(request("x", paused.task_id, paused.context_id)):
        pass
    assert (await http.get("/_ledger")).json()["unverifiable"] == []
    # Had the gateway used a card that dropped the extension, it would flag both.
    live = build_card()
    del live.capabilities.extensions[:]
    ledger.cards[paused.task_id] = live
    flagged = (await http.get("/_ledger")).json()["unverifiable"]
    assert {f["skill"] for f in flagged} == {"flight-search", "book-hotel"}

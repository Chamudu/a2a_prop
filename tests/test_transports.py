"""Bindings and deployments beyond in-process HTTP, using the demo agent."""

import asyncio
import json
import socket

import grpc
import httpx
import pytest
import uvicorn
from a2a.client import ClientConfig, create_client
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import (
    DefaultRequestHandler,
    GrpcHandler,
    LegacyRequestHandler,
)
from a2a.server.tasks import (
    BasePushNotificationSender,
    DatabaseTaskStore,
    InMemoryPushNotificationConfigStore,
    InMemoryTaskStore,
)
from a2a.types import (
    AgentInterface,
    GetTaskRequest,
    StreamResponse,
    SubscribeToTaskRequest,
    TaskPushNotificationConfig,
    TaskState,
    a2a_pb2_grpc,
)
from google.protobuf.json_format import ParseDict
from sqlalchemy.ext.asyncio import create_async_engine
from travel_agent import TravelAgent, build_app, build_card, opt_in, request

from a2a_skill_outcome import OutcomeStatus, read_record

C, P, F, N = OutcomeStatus


def statuses(source):
    return {o.skill_id: o.status for o in read_record(source)}


async def send(client, req, context=None):
    return [e async for e in client.send_message(req, context=context)]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_grpc():
    card, port = build_card(), free_port()
    card.supported_interfaces.insert(
        0,
        AgentInterface(
            protocol_binding="GRPC", protocol_version="1.0", url=f"127.0.0.1:{port}"
        ),
    )
    handler = DefaultRequestHandler(TravelAgent(card), InMemoryTaskStore(), card)
    server = grpc.aio.server()
    server.add_insecure_port(f"127.0.0.1:{port}")
    a2a_pb2_grpc.add_A2AServiceServicer_to_server(GrpcHandler(handler), server)
    await server.start()
    client = await create_client(
        card,
        ClientConfig(
            grpc_channel_factory=grpc.aio.insecure_channel,
            supported_protocol_bindings=["GRPC"],
        ),
    )
    try:
        last = (await send(client, request("hotel full"), opt_in()))[-1]
        assert statuses(last) == {"flight-search": C, "book-hotel": F}
        assert read_record(last)[0].usage == {"search": 1}
        quiet = (await send(client, request("go")))[-1]
        assert read_record(quiet) is None
    finally:
        await client.close()
        await server.stop(None)


async def test_push_notifications_carry_the_record():
    received = []

    def webhook(req):
        received.append(ParseDict(json.loads(req.content), StreamResponse()))
        return httpx.Response(200)

    card, configs = build_card(), InMemoryPushNotificationConfigStore()
    card.capabilities.push_notifications = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(webhook)) as hook:
        handler = DefaultRequestHandler(
            TravelAgent(card),
            InMemoryTaskStore(),
            card,
            push_config_store=configs,
            push_sender=BasePushNotificationSender(hook, configs),
        )
        transport = httpx.ASGITransport(app=build_app(card, handler))
        async with httpx.AsyncClient(transport=transport) as http:
            client = await create_client(card, ClientConfig(httpx_client=http))
            req = request("hotel full")
            req.configuration.task_push_notification_config.CopyFrom(
                TaskPushNotificationConfig(url="https://hook.example/x")
            )
            await send(client, req, opt_in())
    final = [e for e in received if e.HasField("status_update")][-1]
    assert final.status_update.status.state == TaskState.TASK_STATE_FAILED
    assert statuses(final) == {"flight-search": C, "book-hotel": F}


async def test_record_survives_a_server_restart_with_a_database(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path}/tasks.db"
    paused = None
    for text in ("ask which hotel", "that one"):
        card, engine = build_card(), create_async_engine(url)
        handler = DefaultRequestHandler(
            TravelAgent(card), DatabaseTaskStore(engine), card
        )
        transport = httpx.ASGITransport(app=build_app(card, handler))
        async with httpx.AsyncClient(transport=transport) as http:
            client = await create_client(card, ClientConfig(httpx_client=http))
            if paused is None:
                last = (await send(client, request(text), opt_in()))[-1]
                paused = last.status_update
                assert statuses(last) == {"flight-search": C, "book-hotel": N}
            else:
                ids = paused.task_id, paused.context_id
                last = (await send(client, request(text, *ids)))[-1]
                assert statuses(last) == {"flight-search": C, "book-hotel": C}
        await engine.dispose()


async def test_legacy_request_handler():
    card = build_card()
    handler = LegacyRequestHandler(TravelAgent(card), InMemoryTaskStore(), card)
    transport = httpx.ASGITransport(app=build_app(card, handler))
    async with httpx.AsyncClient(transport=transport) as http:
        client = await create_client(card, ClientConfig(httpx_client=http))
        last = (await send(client, request("hotel full"), opt_in()))[-1]
    assert statuses(last) == {"flight-search": C, "book-hotel": F}


@pytest.fixture
async def live():
    """Yield a card for the demo agent on a real HTTP port."""
    card, port = build_card(), free_port()
    for interface in card.supported_interfaces:
        interface.url = interface.url.replace("agent", f"127.0.0.1:{port}", 1)
    config = uvicorn.Config(build_app(card), port=port, log_level="error")
    server = uvicorn.Server(config)
    running = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    yield card
    server.should_exit = True
    await running


async def test_live_stream_and_subscriber_see_the_same_record(live):
    client = await create_client(live, ClientConfig())
    stream = client.send_message(request("pause then hotel full"), context=opt_in())
    task_id = (await anext(stream)).task.id

    async def subscribe():
        return [e async for e in client.subscribe(SubscribeToTaskRequest(id=task_id))]

    subscriber = asyncio.create_task(subscribe())
    mine = [e async for e in stream]
    theirs = await asyncio.wait_for(subscriber, 10)
    assert statuses(mine[-1]) == {"flight-search": C, "book-hotel": F}
    assert read_record(theirs[-1]) == read_record(mine[-1])
    await client.close()


async def test_concurrent_tasks_do_not_mix_records(live):
    async with httpx.AsyncClient(timeout=60) as http:
        client = await create_client(live, ClientConfig(httpx_client=http))

        async def one(i):
            text = "hotel full" if i % 2 else "go"
            last = (await send(client, request(text), opt_in()))[-1]
            assert statuses(last) == {
                "flight-search": C,
                "book-hotel": F if i % 2 else C,
            }
            assert read_record(last)[0].usage == {"search": 1}
            task = await client.get_task(GetTaskRequest(id=last.status_update.task_id))
            assert read_record(task) == read_record(last)

        await asyncio.gather(*(one(i) for i in range(200)))


def test_server_call_context_default_is_opted_out():
    assert ServerCallContext().requested_extensions == set()

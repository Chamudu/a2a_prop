"""Demo agent and client. Run `uv run python examples/travel_agent.py`.

Runs in one process, with the A2A client calling the server over JSON-RPC/SSE.
The flights and bookings are fake.
"""

import asyncio
import uuid

import httpx
from a2a.client import ClientCallContext, ClientConfig, create_client
from a2a.client.service_parameters import ServiceParametersFactory, with_a2a_extensions
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler, RequestHandler
from a2a.server.routes import (
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    Role,
    SendMessageRequest,
    TaskState,
)
from starlette.applications import Starlette

from a2a_skill_outcome import (
    EXTENSION_URI,
    OutcomeStatus,
    SkillOutcomeUpdater,
    declare,
    meter,
    read_record,
)


def build_card() -> AgentCard:
    card = AgentCard(
        name="Travel agent",
        description="Finds flights and books hotels.",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(id=i, name=i, description=i, tags=["travel"])
            for i in ("flight-search", "book-hotel", "currency-convert")
        ],
        supported_interfaces=[
            AgentInterface(
                protocol_binding=binding, protocol_version="1.0", url=f"http://agent{p}"
            )
            for binding, p in (("JSONRPC", "/rpc"), ("HTTP+JSON", "/rest"))
        ],
    )
    declare(card, {"flight-search": ["search"], "book-hotel": ["booking"]})
    return card


class TravelAgent(AgentExecutor):
    """Searches for a flight, then books a hotel, which fails if it is "full"."""

    def __init__(self, card: AgentCard) -> None:
        self.card = card
        self.running: dict[str, SkillOutcomeUpdater] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = SkillOutcomeUpdater(event_queue, context, self.card)
        self.running[updater.task_id] = updater
        try:
            await self.travel(context, event_queue, updater)
        finally:
            del self.running[updater.task_id]

    async def travel(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        updater: SkillOutcomeUpdater,
    ) -> None:
        resumed = context.current_task is not None
        if not resumed:
            await event_queue.enqueue_event(updater.new_task(context.message))
        text = context.get_user_input()
        if "slow start" in text:
            await asyncio.sleep(30)

        if not resumed:
            await updater.start_work()
            await updater.add_artifact([Part(text="UL 504, 09:40")], "flights")
            updater.record(
                "flight-search", OutcomeStatus.COMPLETED, ["flights"], {"search": 1}
            )
            if "pause" in text:
                await asyncio.sleep(0.3)
            if "slow booking" in text:
                await asyncio.sleep(30)
            await updater.start_work()
            if "crash" in text:
                raise RuntimeError("simulated crash")
            if "which hotel" in text:
                updater.record("book-hotel", OutcomeStatus.NOT_ATTEMPTED)
                await updater.requires_input()
                return

        if "full" in text:
            updater.record("book-hotel", OutcomeStatus.FAILED)
            await updater.failed()
            return
        await updater.add_artifact([Part(text="Booked: room 12")], "booking")
        updater.record(
            "book-hotel", OutcomeStatus.COMPLETED, ["booking"], {"booking": 1}
        )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # The running updater also knows outcomes that are not published yet.
        updater = self.running.get(context.task_id or "")
        updater = updater or SkillOutcomeUpdater(event_queue, context, self.card)
        await updater.cancel()


def build_app(card: AgentCard, handler: RequestHandler | None = None) -> Starlette:
    handler = handler or DefaultRequestHandler(
        agent_executor=TravelAgent(card),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    return Starlette(
        routes=[
            *create_agent_card_routes(card),
            *create_jsonrpc_routes(request_handler=handler, rpc_url="/rpc"),
            *create_rest_routes(request_handler=handler, path_prefix="/rest"),
        ]
    )


def opt_in() -> ClientCallContext:
    """Return a call context that activates the extension."""
    return ClientCallContext(
        service_parameters=ServiceParametersFactory.create(
            [with_a2a_extensions([EXTENSION_URI])]
        )
    )


def request(text: str, task_id: str = "", context_id: str = "") -> SendMessageRequest:
    return SendMessageRequest(
        message=Message(
            message_id=str(uuid.uuid4()),
            role=Role.ROLE_USER,
            parts=[Part(text=text)],
            task_id=task_id,
            context_id=context_id,
        )
    )


async def main() -> None:
    card = build_card()
    transport = httpx.ASGITransport(app=build_app(card))
    async with httpx.AsyncClient(transport=transport) as http:
        client = await create_client(card, ClientConfig(httpx_client=http))
        record = None
        async for event in client.send_message(
            request("Fly me to Colombo, hotel is full"), context=opt_in()
        ):
            if event.HasField("status_update"):
                record = read_record(event)
                state = TaskState.Name(event.status_update.status.state)
                print(state, [o.to_dict() for o in record or []])

    print("\nWhat a gateway can meter from the last update:")
    for reading in meter(card, record):
        claim = reading.claim
        if claim is None:
            print(f"  {reading.skill_id}: unknown (no claim)")
        else:
            print(f"  {reading.skill_id}: {claim.status.name} {dict(claim.usage)}")


if __name__ == "__main__":
    asyncio.run(main())

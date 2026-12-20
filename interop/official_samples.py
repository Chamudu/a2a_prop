"""Run skill outcomes against agents from a2aproject/a2a-samples.

    git clone https://github.com/a2aproject/a2a-samples /tmp/a2a-samples
    uv run --with google-adk python interop/official_samples.py /tmp/a2a-samples

No API key is needed. The dice agent keeps its real tools and ADK tool loop, and
only the Gemini model is replaced by a scripted one.
"""

import asyncio
import contextlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import httpx
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part

sys.path.insert(0, str(Path(__file__).parents[1] / "examples"))
from travel_agent import build_app, opt_in, request

from a2a_skill_outcome import (
    OutcomeStatus,
    SkillOutcomeUpdater,
    declare,
    meter,
    read_record,
)

AGENTS = Path(sys.argv[1]).resolve() / "samples/python/agents"


def load(path):
    """Import one sample module by path, without adding its folder to sys.path."""
    spec = importlib.util.spec_from_file_location(f"sample_{path.parent.name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def card_for(name, skills, units):
    card = AgentCard(
        name=name,
        description=name,
        version="1",
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id=s, name=s, description=s, tags=["x"]) for s in skills],
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC",
                protocol_version="1.0",
                url="http://agent/rpc",
            )
        ],
    )
    declare(card, units)
    return card


@contextlib.asynccontextmanager
async def served(card, executor):
    handler = DefaultRequestHandler(executor, InMemoryTaskStore(), card)
    transport = httpx.ASGITransport(app=build_app(card, handler))
    async with httpx.AsyncClient(transport=transport) as http:
        yield await create_client(card, ClientConfig(httpx_client=http))


async def last_event(client, text):
    return [e async for e in client.send_message(request(text), context=opt_in())][-1]


async def unmodified(folder, script, port, sdk, text):
    """An opted-in client must work with an agent that knows nothing about this."""
    command = ["uv", "run", "-q", "--no-project", "--isolated", "--with", sdk]
    command += ["--with", "uvicorn", "python", script]
    env = {k: v for k, v in os.environ.items() if not k.startswith("VIRTUAL_ENV")}
    with subprocess.Popen(  # noqa: ASYNC220
        command, cwd=AGENTS / folder, env=env, stdout=subprocess.DEVNULL
    ) as process:
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                for _ in range(240):
                    with contextlib.suppress(Exception):
                        card = await A2ACardResolver(
                            http, f"http://127.0.0.1:{port}"
                        ).get_agent_card()
                        break
                    await asyncio.sleep(0.25)
                client = await create_client(card, ClientConfig(httpx_client=http))
                event = await last_event(client, text)
                assert read_record(event) is None
                assert all(r.claim is None for r in meter(card, None))
                return event.WhichOneof("payload")
        finally:
            process.terminate()


class HelloExecutor(AgentExecutor):
    """The helloworld executor, changed to report its one skill."""

    def __init__(self, card, agent):
        self.card, self.agent = card, agent

    async def execute(self, context, event_queue):
        updater = SkillOutcomeUpdater(event_queue, context, self.card)
        await event_queue.enqueue_event(updater.new_task(context.message))
        answer = await self.agent.invoke(context.get_user_input())
        await updater.add_artifact([Part(text=answer)], "answer")
        updater.record("echo_bot", OutcomeStatus.COMPLETED, ["answer"])
        await updater.complete()

    async def cancel(self, context, event_queue):
        await SkillOutcomeUpdater(event_queue, context, self.card).cancel()


def scripted_model(calls):
    """Return an ADK model that makes the given tool calls, then answers."""
    from google.adk.models import BaseLlm, LlmResponse
    from google.genai import types

    class Scripted(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            done = sum(
                bool(p.function_response)
                for c in llm_request.contents
                for p in c.parts or []
            )
            if done < len(calls):
                name, args = calls[done]
                part = types.Part.from_function_call(name=name, args=args)
            else:
                part = types.Part.from_text(text="Done.")
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    return Scripted(model="scripted")


class DiceExecutor(AgentExecutor):
    """Maps each ADK tool result to one application of a skill."""

    def __init__(self, card, dice):
        self.card, self.dice = card, dice

    async def execute(self, context, event_queue):
        from google.genai import types

        updater = SkillOutcomeUpdater(event_queue, context, self.card)
        await event_queue.enqueue_event(updater.new_task(context.message))
        runner = self.dice._runner
        session = await runner.session_service.create_session(
            app_name=runner.app_name, user_id="u"
        )
        content = types.Content(
            role="user", parts=[types.Part.from_text(text=context.get_user_input())]
        )
        try:
            async for event in runner.run_async(
                user_id="u", session_id=session.id, new_message=content
            ):
                for result in event.get_function_responses():
                    artifact_id = f"{result.name}-{result.id}"
                    await updater.add_artifact(
                        [Part(text=str(result.response))], artifact_id
                    )
                    updater.record(
                        result.name, OutcomeStatus.COMPLETED, [artifact_id], {"call": 1}
                    )
                    await updater.start_work()
        except Exception:
            # ADK does not say which tool raised, so find it from the unanswered call.
            session = await runner.session_service.get_session(
                app_name=runner.app_name, user_id="u", session_id=session.id
            )
            asked = {
                c.id: c.name for e in session.events for c in e.get_function_calls()
            }
            for e in session.events:
                for r in e.get_function_responses():
                    asked.pop(r.id, None)
            for name in asked.values():
                updater.record(name, OutcomeStatus.FAILED)
            await updater.failed()
            return
        await updater.complete()

    async def cancel(self, context, event_queue):
        await SkillOutcomeUpdater(event_queue, context, self.card).cancel()


async def dice(calls):
    module = load(AGENTS / "dice_agent_rest/agent.py")
    agent = module.DiceAgent()
    agent._agent.model = scripted_model(calls)
    skills = ["roll_dice", "check_prime"]
    card = card_for("dice", skills, {s: ["call"] for s in skills})
    async with served(card, DiceExecutor(card, agent)) as client:
        event = await last_event(client, "roll and check")
    return [(o.skill_id, o.status.name, dict(o.usage)) for o in read_record(event)]


async def main():
    kind = await unmodified("helloworld", "__main__.py", 9999,
                            "a2a-sdk[http-server]==1.1.0", "hi")  # fmt: skip
    print("PASS helloworld, unmodified: opted-in client works, no record;", kind)
    kind = await unmodified("number_guessing_game", "agent_Alice.py", 8001,
                            "a2a-sdk[http-server]==0.3.0", "50")  # fmt: skip
    print("PASS number_guessing_game, unmodified, protocol v0.3: no record;", kind)

    card = card_for("hello", ["echo_bot"], {})
    agent = load(AGENTS / "helloworld/agent_executor.py").HelloWorldAgent()
    async with served(card, HelloExecutor(card, agent)) as client:
        (outcome,) = read_record(await last_event(client, "hi"))
    assert (outcome.skill_id, outcome.status) == ("echo_bot", OutcomeStatus.COMPLETED)
    print("PASS helloworld, adapted:", outcome.to_dict())

    roll, prime = ("roll_dice", {"N": 20}), ("check_prime", {"nums": [7]})
    result = await dice([roll, roll, prime])
    assert result == [
        ("roll_dice", "COMPLETED", {"call": 2}),
        ("check_prime", "COMPLETED", {"call": 1}),
    ]
    print("PASS dice agent, real ADK tool loop:", result)
    result = await dice([roll, ("check_prime", {"nums": ["seven"]})])
    assert result == [
        ("roll_dice", "COMPLETED", {"call": 1}),
        ("check_prime", "FAILED", {}),
    ]
    print("PASS dice agent, second tool raises:", result)


if __name__ == "__main__":
    asyncio.run(main())

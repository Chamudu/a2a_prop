"""Run the A2A conformance kit's own Python agent with skill outcomes added.

    git clone https://github.com/a2aproject/a2a-tck /tmp/a2a-tck
    uv run python interop/tck_agent.py /tmp/a2a-tck always
    cd /tmp/a2a-tck && ./run_tck.py --sut-host http://127.0.0.1:9999

Modes:
    off      the kit's agent as it is
    declared the card declares the extension, and records are sent on request
    always   every task and status carries a record, even without opting in, to
             show that the extra metadata breaks nothing
"""

import asyncio
import contextvars
import os
import sys
from pathlib import Path

from a2a_skill_outcome import OutcomeStatus, SkillOutcomeUpdater, declare

kit, mode = Path(sys.argv[1]), sys.argv[2]
if mode not in ("off", "declared", "always"):
    raise SystemExit(__doc__)

source = (kit / "sut/a2a-python/sut_agent.py").read_text()
# Listen on this machine only.
source = source.replace("'0.0.0.0'", "'127.0.0.1'").replace("[::]", "127.0.0.1")
agent = {"__name__": "tck_agent"}
exec(compile(source, "sut_agent.py", "exec"), agent)

if mode != "off":
    cards, context = [], contextvars.ContextVar("context")
    plain_card, plain_task = agent["AgentCard"], agent["new_task_from_user_message"]
    executor = agent["TckAgentExecutor"]

    def make_card(**fields):
        cards.append(plain_card(**fields))
        declare(cards[0], {"tck": ["call"]})
        return cards[0]

    def make_updater(event_queue, task_id=None, context_id=None):
        updater = SkillOutcomeUpdater(event_queue, context.get(), cards[0])
        updater.active |= mode == "always"
        if not updater.outcomes:
            updater.record("tck", OutcomeStatus.COMPLETED, usage={"call": 1})
        return updater

    def make_task(message):
        return make_updater(None).new_task(message) if cards else plain_task(message)

    def with_context(method):
        async def call(self, request_context, event_queue):
            context.set(request_context)
            await method(self, request_context, event_queue)

        return call

    executor.execute = with_context(executor.execute)
    executor.cancel = with_context(executor.cancel)
    agent.update(
        AgentCard=make_card,
        TaskUpdater=make_updater,
        new_task_from_user_message=make_task,
    )

os.environ.setdefault("SUT_HOST", "127.0.0.1:9999")
asyncio.run(agent["main"]())

"""A metering gateway: a reverse proxy that totals agent-reported usage per skill.

    uv run python interop/serve.py 9700
    uv run python interop/gateway.py http://127.0.0.1:9700 9800
    # send A2A requests to port 9800, then:
    curl http://127.0.0.1:9800/_ledger

It reads JSON-RPC and HTTP+JSON responses, blocking or streamed, without changing
them. Each task's latest record replaces its earlier one, because records are
cumulative, so reading the same task twice never counts it twice.

Only tasks that have ended are counted. Before it reports, the gateway asks the agent
for every task it has not seen the end of, because the client may have left early,
asked for an immediate reply, or be waiting for a push notification. A real gateway
would need credentials for that.

To meter clients that did not opt in, the gateway asks for the extension itself.
Those clients then see extra metadata, which they ignore if they don't understand
it. That is a choice the deployment makes, not the client.
"""

import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

import httpx
from a2a.client import A2ACardResolver, A2AClientError, ClientConfig, create_client
from a2a.extensions.common import HTTP_EXTENSION_HEADER, get_requested_extensions
from a2a.types import AgentCard, GetTaskRequest, StreamResponse, TaskState
from a2a.utils.errors import A2AError
from google.protobuf.json_format import ParseDict, ParseError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from a2a_skill_outcome import (
    EXTENSION_URI,
    Reading,
    SkillOutcome,
    SkillOutcomeError,
    is_stale,
    meter,
    read_record,
)

HOP_BY_HOP = {"connection", "content-length", "host", "transfer-encoding"}


ENDED = {
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_REJECTED,
}
# Usage is the agent's own claim. A larger one is flagged rather than counted.
MAX_QUANTITY = 1e9


@dataclass
class Entry:
    """What the gateway knows about one task."""

    card: AgentCard
    record: list[SkillOutcome] | None = None
    ended: bool = False
    stale: bool | None = False  # None if the record does not say.


@dataclass
class Ledger:
    """The latest record per task, and the card each task started under.

    Keyed by task ID, which is unique only within one agent. A gateway in front of
    several agents would need the agent in the key too.
    """

    tasks: dict[str, Entry] = field(default_factory=dict)
    rejected: int = 0

    def note(
        self,
        task_id: str,
        card: AgentCard,
        state: TaskState,
        record: list[SkillOutcome] | None,
        stale: bool | None,
    ) -> None:
        """Keep what one response says about a task."""
        entry = self.tasks.setdefault(task_id, Entry(card))
        ended = state in ENDED
        if entry.ended and not ended:
            return  # An older event that arrived late.
        if record is not None:
            if stale is None and entry.ended and entry.record is not None:
                stale = entry.stale  # Already settled when the end was seen.
            entry.record, entry.stale = record, stale
        elif ended and not entry.ended:
            entry.stale = entry.record is not None
        entry.ended = ended

    def totals(self) -> dict[str, Any]:
        outcomes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        usage: dict[str, dict[str, dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )
        flags = []
        ended = {t: e for t, e in self.tasks.items() if e.ended}
        for task_id, entry in ended.items():
            for r in meter(entry.card, entry.record):
                if r.claim is None:
                    continue
                if why := [*r.unverifiable, *_too_large(r)]:
                    flags.append({"task": task_id, "skill": r.skill_id, "why": why})
                    continue
                outcomes[r.skill_id][r.claim.status.name] += 1
                for unit, quantity in r.claim.usage.items():
                    usage[r.skill_id][r.claim.status.name][unit] += quantity
        return {
            "tasks": len(ended),
            "openTasks": len(self.tasks) - len(ended),
            "outcomes": json.loads(json.dumps(outcomes)),
            "usage": json.loads(json.dumps(usage)),
            "unverifiable": flags,
            "stale": [t for t, e in ended.items() if e.stale],
            "staleUnknown": [
                t for t, e in ended.items() if e.record is not None and e.stale is None
            ],
            "unreported": [t for t, e in ended.items() if e.record is None],
            "rejectedRecords": self.rejected,
        }


def _too_large(reading: Reading) -> list[str]:
    claimed = reading.claim.usage.items() if reading.claim else ()
    return [f"{unit!r} is over the limit" for unit, q in claimed if q > MAX_QUANTITY]


def build_gateway(
    upstream: str, http: httpx.AsyncClient, opt_in: bool = True
) -> Starlette:
    ledger = Ledger()

    async def current_card() -> AgentCard:
        return await A2ACardResolver(http, upstream).get_agent_card()

    def observe(payload: Any, card: AgentCard) -> None:
        """Record what one JSON response or SSE event says about its tasks."""
        body = payload.get("result", payload) if isinstance(payload, dict) else None
        if not isinstance(body, dict):
            return
        if isinstance(body.get("tasks"), list):
            for task in body["tasks"]:
                observe({"task": task}, card)
            return
        if "status" in body and "id" in body:
            body = {"task": body}
        if "task" not in body and "statusUpdate" not in body:
            return
        try:
            event = ParseDict(body, StreamResponse(), ignore_unknown_fields=True)
        except ParseError:
            ledger.rejected += 1
            return
        note(event, card)

    def note(event: StreamResponse, card: AgentCard) -> None:
        source = event.task if event.HasField("task") else event.status_update
        task_id = event.task.id or event.status_update.task_id
        record: list[SkillOutcome] | None = None
        stale: bool | None = False  # A status update carries its own record.
        try:
            record = read_record(event)
            if event.HasField("task"):
                stale = is_stale(event.task)
        except SkillOutcomeError:
            ledger.rejected += 1
        if task_id:
            ledger.note(task_id, card, source.status.state, record, stale)

    async def refresh() -> None:
        """Ask the agent for every task whose end has not been seen."""
        open_tasks = [(t, e.card) for t, e in ledger.tasks.items() if not e.ended]
        for task_id, card in open_tasks:
            client = await create_client(card, ClientConfig(httpx_client=http))
            try:
                task = await client.get_task(GetTaskRequest(id=task_id))
            except (A2AClientError, A2AError):
                continue  # Still open. It is tried again next time.
            note(StreamResponse(task=task), card)

    async def show(_: Request) -> Response:
        await refresh()
        return JSONResponse(ledger.totals())

    async def proxy(request: Request) -> Response:
        # Read before the request is forwarded, because the card can change while a
        # blocking call runs. A task keeps the first card it was seen with.
        card = await current_card()
        headers = {k: v for k, v in request.headers.items() if k not in HOP_BY_HOP}
        if opt_in:
            asked = get_requested_extensions(
                [headers.get(HTTP_EXTENSION_HEADER.lower(), "")]
            )
            headers[HTTP_EXTENSION_HEADER] = ",".join(sorted(asked | {EXTENSION_URI}))
            headers.pop(HTTP_EXTENSION_HEADER.lower(), None)
        upstream_request = http.build_request(
            request.method,
            upstream + request.url.path,
            params=request.query_params,
            headers=headers,
            content=await request.body(),
        )
        response = await http.send(upstream_request, stream=True)
        out_headers = {k: v for k, v in response.headers.items() if k not in HOP_BY_HOP}
        if "text/event-stream" in response.headers.get("content-type", ""):

            async def relay():
                buffer = ""
                async for chunk in response.aiter_text():
                    yield chunk
                    buffer += chunk
                    *lines, buffer = buffer.split("\n")
                    for line in lines:
                        if line.startswith("data:"):
                            try:
                                observe(json.loads(line[5:]), card)
                            except json.JSONDecodeError:
                                ledger.rejected += 1
                await response.aclose()

            return StreamingResponse(relay(), response.status_code, out_headers)
        content = await response.aread()
        if "json" in response.headers.get("content-type", ""):
            try:
                observe(json.loads(content), card)
            except json.JSONDecodeError:
                ledger.rejected += 1
        return Response(content, response.status_code, out_headers)

    app = Starlette(
        routes=[
            Route("/_ledger", show),
            Route("/{path:path}", proxy, methods=["GET", "POST", "DELETE", "PUT"]),
        ]
    )
    app.state.ledger = ledger
    return app


if __name__ == "__main__":
    import asyncio

    import uvicorn

    async def main() -> None:
        async with httpx.AsyncClient(timeout=None) as http:
            app = build_gateway(sys.argv[1].rstrip("/"), http)
            port = int(sys.argv[2]) if len(sys.argv) > 2 else 9800
            config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
            await uvicorn.Server(config).serve()

    asyncio.run(main())

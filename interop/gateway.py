"""A metering gateway: a reverse proxy that totals agent-reported usage per skill.

    uv run python interop/serve.py 9700
    uv run python interop/gateway.py http://127.0.0.1:9700 9800
    # send A2A requests to port 9800, then:
    curl http://127.0.0.1:9800/_ledger

It reads JSON-RPC and HTTP+JSON responses, blocking or streamed, without changing
them. Each task's latest record replaces its earlier one, because records are
cumulative, so reading the same task twice never counts it twice.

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
from a2a.client import A2ACardResolver
from a2a.extensions.common import HTTP_EXTENSION_HEADER, get_requested_extensions
from a2a.types import AgentCard, StreamResponse, Task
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
    meter,
    read_record,
)

HOP_BY_HOP = {"connection", "content-length", "host", "transfer-encoding"}


@dataclass
class Ledger:
    """The latest record per task, and the card each task started under."""

    records: dict[str, list[SkillOutcome]] = field(default_factory=dict)
    cards: dict[str, AgentCard] = field(default_factory=dict)
    rejected: int = 0

    def readings(self) -> dict[str, list[Reading]]:
        return {
            task_id: meter(self.cards[task_id], record)
            for task_id, record in self.records.items()
        }

    def totals(self) -> dict[str, Any]:
        usage: dict[str, dict[str, dict[str, float]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(float))
        )
        flags = []
        for task_id, readings in self.readings().items():
            for r in readings:
                if r.claim is None:
                    continue
                if r.unverifiable:
                    flags.append(
                        {"task": task_id, "skill": r.skill_id, "why": r.unverifiable}
                    )
                    continue
                for unit, quantity in r.claim.usage.items():
                    usage[r.skill_id][r.claim.status.name][unit] += quantity
        return {
            "tasks": len(self.records),
            "usage": json.loads(json.dumps(usage)),
            "unverifiable": flags,
            "rejectedRecords": self.rejected,
        }


def build_gateway(
    upstream: str, http: httpx.AsyncClient, opt_in: bool = True
) -> Starlette:
    ledger = Ledger()

    async def current_card() -> AgentCard:
        # Fetched again per new task, so each task is metered against the card
        # that was live when it started.
        return await A2ACardResolver(http, upstream).get_agent_card()

    async def observe(payload: Any) -> None:
        """Record the outcome carried by one JSON response or SSE event."""
        body = payload.get("result", payload) if isinstance(payload, dict) else None
        if not isinstance(body, dict):
            return
        try:
            if "task" in body or "statusUpdate" in body:
                event = ParseDict(body, StreamResponse(), ignore_unknown_fields=True)
                task_id = event.task.id or event.status_update.task_id
            elif "status" in body and "id" in body:
                event = ParseDict(body, Task(), ignore_unknown_fields=True)
                task_id = event.id
            else:
                return
            record = read_record(event)
        except (ParseError, SkillOutcomeError):
            ledger.rejected += 1
            return
        if record is None or not task_id:
            return
        if task_id not in ledger.cards:
            ledger.cards[task_id] = await current_card()
        ledger.records[task_id] = record

    async def show(_: Request) -> Response:
        return JSONResponse(ledger.totals())

    async def proxy(request: Request) -> Response:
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
                                await observe(json.loads(line[5:]))
                            except json.JSONDecodeError:
                                ledger.rejected += 1
                await response.aclose()

            return StreamingResponse(relay(), response.status_code, out_headers)
        content = await response.aread()
        if "json" in response.headers.get("content-type", ""):
            try:
                await observe(json.loads(content))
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

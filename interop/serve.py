"""Serve the demo travel agent on a real port, for clients in other languages.

uv run python interop/serve.py 9700
"""

import sys
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).parents[1] / "examples"))
from travel_agent import build_app, build_card

port = int(sys.argv[1]) if len(sys.argv) > 1 else 9700
card = build_card()
for interface in card.supported_interfaces:
    interface.url = interface.url.replace("agent", f"127.0.0.1:{port}", 1)
uvicorn.run(build_app(card), host="127.0.0.1", port=port, log_level="error")

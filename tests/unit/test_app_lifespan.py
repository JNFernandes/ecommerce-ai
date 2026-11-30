"""The full ASGI app answers uvicorn's ``lifespan`` messages (startup and shutdown run).

``httpx.ASGITransport`` never sends a ``lifespan`` scope, so this test drives the app the way
uvicorn does: a middleware that assumed every scope has a ``path`` made uvicorn conclude
"lifespan unsupported" and skip the startup hook (consumer, worker, relay never started).
"""

import asyncio

from starlette.types import Message

from ecommerce_ai.infrastructure.health import DependencyStatus
from ecommerce_ai.infrastructure.settings import Settings
from ecommerce_ai.main import create_app
from tests.support.probes import FakeProbe


async def test_should_complete_startup_and_shutdown_when_driven_like_uvicorn() -> None:
    app = create_app(
        Settings(), probes=[FakeProbe("database", critical=True, status=DependencyStatus.UP)]
    )
    inbox: asyncio.Queue[Message] = asyncio.Queue()
    await inbox.put({"type": "lifespan.startup"})
    sent: list[str] = []

    async def receive() -> Message:
        return await inbox.get()

    async def send(message: Message) -> None:
        sent.append(message["type"])
        if message["type"] == "lifespan.startup.complete":
            await inbox.put({"type": "lifespan.shutdown"})

    await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)

    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]

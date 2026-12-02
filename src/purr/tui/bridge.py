"""The TUI's seat on the bus: forwards events into Textual and sends requests for it."""

import asyncio

from pipecat.bus import BusMessage
from pipecat.workers.base_worker import BaseWorker
from textual.app import App
from textual.message import Message

from purr.jobs import R, Request, request
from purr.messages import PurrEvent


class BusEvent(Message):
    """A Purr event from the bus, delivered to the Textual app."""

    def __init__(self, event: PurrEvent) -> None:
        super().__init__()
        self.event = event


class UIWorker(BaseWorker):
    """Bus participant for the TUI.

    Every :class:`PurrEvent` is posted to the app as a :class:`BusEvent`, and
    screens send requests through :meth:`request` (see :mod:`purr.jobs`), the same
    way the voice agent will.
    """

    def __init__(self, app: App, name: str = "tui"):
        super().__init__(name)
        self._app = app
        self._on_the_bus = asyncio.Event()  # Purr's started: requests can go

    async def on_activated(self, args: dict | None) -> None:
        await super().on_activated(args)
        self._on_the_bus.set()

    async def on_bus_message(self, message: BusMessage) -> None:
        await super().on_bus_message(message)
        if isinstance(message, PurrEvent):
            self._app.post_message(BusEvent(message))

    async def request(self, req: Request[R]) -> R:
        """Send ``req`` and wait for its reply; raises the PurrError it came back with.
        Before Purr's on the bus (it starts behind the splash), it waits till it is."""
        await self._on_the_bus.wait()
        return await request(self, req)

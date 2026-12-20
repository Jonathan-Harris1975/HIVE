"""Private Koyeb mux, no browser-facing routes or signing credentials."""

import asyncio
import os

from crypto_service import app as ingress
from owner_delivery import ROUTE, PrivateOwnerDelivery, settings
from owner_outbound import configured


class PrivateApp:
    def __init__(self, crypto, delivery, outbound=None):
        self.crypto = crypto
        self.delivery = delivery
        self.outbound = outbound

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("raw_path") == ROUTE:
            return await self.delivery(scope, receive, send)
        if scope.get("type") == "lifespan" and self.outbound is not None:
            async def receive_events():
                event = await receive()
                if event.get("type") == "lifespan.startup":
                    self.outbound.start()
                elif event.get("type") == "lifespan.shutdown":
                    await asyncio.to_thread(self.outbound.stop)
                return event
            return await self.crypto(scope, receive_events, send)
        return await self.crypto(scope, receive, send)


app = PrivateApp(ingress, PrivateOwnerDelivery(settings(os.environ)), configured(os.environ))

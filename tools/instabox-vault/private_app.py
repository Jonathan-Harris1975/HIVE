"""Private Koyeb mux, no browser-facing routes or signing credentials."""

import asyncio
import os

from crypto_service import app as ingress
from lifecycle_guard import AdmissionFence, lifecycle_path, respond
from owner_delivery import ROUTE, PrivateOwnerDelivery, settings
from owner_outbound import configured


class PrivateApp:
    def __init__(self, crypto, delivery, outbound=None, *, fence=None):
        self.crypto = crypto
        self.delivery = delivery
        self.outbound = outbound
        self.fence = fence
        if fence is not None:
            self.crypto.fence = fence
            self.delivery.fence = fence
            if self.outbound is not None:
                self.outbound.fence = fence

    async def __call__(self, scope, receive, send):
        if lifecycle_path(scope):
            if self.fence is None:
                return await respond(send, 404, {"status": "not_found"})
            configured = self.crypto.config is not None and (
                self.delivery.config is not None or self.outbound is not None)
            return await self.fence.handle(scope, receive, send, configured)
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


app = PrivateApp(ingress, PrivateOwnerDelivery(settings(os.environ)), configured(os.environ),
                 fence=AdmissionFence.from_env(os.environ, "vault-crypto"))

"""Private Koyeb mux, no browser-facing routes or signing credentials."""

import os

from crypto_service import app as ingress
from owner_delivery import ROUTE, PrivateOwnerDelivery, settings


class PrivateApp:
    def __init__(self, crypto, delivery):
        self.crypto = crypto
        self.delivery = delivery

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("raw_path") == ROUTE:
            return await self.delivery(scope, receive, send)
        return await self.crypto(scope, receive, send)


app = PrivateApp(ingress, PrivateOwnerDelivery(settings(os.environ)))

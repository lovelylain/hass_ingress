"""Test what the proxy forwards to the upstream server."""

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from yarl import URL

from custom_components.ingress import CONFIG_SCHEMA, setup_domain
from custom_components.ingress.config import IngressStore
from custom_components.ingress.const import DOMAIN
from custom_components.ingress.ingress import IngressView


@pytest.mark.parametrize(
    "query",
    [
        "access_token=ab%2Bcd%2Fef%3D%3D",
        "q=a+b&r=c%20d",
        "v=%26x%3D1%23&p=100%25&u=%C3%A9",
        "flag&empty=&a=1&a=2",
    ],
)
async def test_query_string_is_forwarded_unchanged(hass, aiohttp_client, socket_enabled, query):
    async def upstream(request):
        received = request.url.raw_query_string
        if "upgrade" not in request.headers.get("Connection", "").lower():
            return web.Response(text=received)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_str(received)
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/ws", upstream)
    async with TestServer(app) as server:
        config = CONFIG_SCHEMA(
            {DOMAIN: {"app": {"url": str(server.make_url("/")), "static_token": "secret"}}}
        )
        store = IngressStore()
        await setup_domain(hass, {"config": store, "panels": set()}, config)
        view = IngressView(hass, store, async_get_clientsession(hass))

        async def proxy(request):
            return await view._handle(request, **request.match_info)

        front = web.Application()
        front.router.add_get("/api/ingress/{name}/{path:.*}", proxy)
        client = await aiohttp_client(front)
        url = URL(f"/api/ingress/app/ws?{query}", encoded=True)
        cookie = {"Cookie": "ingress_token=t-secret"}
        async with client.get(url, headers=cookie) as response:
            assert await response.text() == query
        async with client.ws_connect(url, headers=cookie) as ws:
            assert (await ws.receive()).data == query

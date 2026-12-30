"""Exercise Ingress permissions with Home Assistant accounts and sessions."""

from unittest.mock import Mock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.ingress import CONFIG_SCHEMA, setup_domain
from custom_components.ingress.config import IngressStore
from custom_components.ingress.const import DOMAIN
from custom_components.ingress.ingress import IngressView
from custom_components.ingress.websocket_api import (
    handle_generate_token,
    handle_refresh_token,
)


async def login(hass, user):
    refresh = await hass.auth.async_create_refresh_token(user, client_id="https://example.org/")
    connection = Mock(user=user, refresh_token_id=refresh.id)
    handle_generate_token(hass, connection, {"id": 1})
    return connection, connection.send_result.call_args.args[1]["session"]


async def test_refresh_requires_original_login(hass):
    store = IngressStore()
    hass.data[DOMAIN] = {"config": store}
    user = await hass.auth.async_create_user("Reader")
    original, session = await login(hass, user)
    second, _ = await login(hass, user)
    other, _ = await login(hass, await hass.auth.async_create_user("Other"))
    msg = {"id": 2, "session": session}
    handle_refresh_token(hass, original, msg)
    original.send_result.assert_called_with(2, {"user_id": user.id})
    store._user_tokens[session]["expire"] -= 60
    expires = store._user_tokens[session]["expire"]
    for connection in (second, other, original):
        if connection is original:
            refresh = hass.auth.async_get_refresh_token(original.refresh_token_id)
            hass.auth.async_remove_refresh_token(refresh)
        handle_refresh_token(hass, connection, msg)
        connection.send_error.assert_called_once()
        assert store._user_tokens[session]["expire"] == expires


@pytest.fixture
async def proxy(hass, aiohttp_client, socket_enabled):
    hits = []

    async def upstream(request):
        hits.append(request.path)
        if request.headers.get("Upgrade") == "websocket":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_str("connected")
            async for msg in ws:
                await ws.send_str(msg.data)
            return ws
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", upstream)
    async with TestServer(app) as server:
        url = str(server.make_url("/"))
        panels = {
            "private": {"url": url, "require_admin": True},
            "static": {"url": url, "require_admin": True, "static_token": "secret"},
            "external": {"url": url, "work_mode": "auth", "require_admin": True},
            "public": {"url": url, "static_token": "open"},
            "child": {
                "url": url,
                "parent": "public",
                "work_mode": "subapp",
                "require_admin": True,
                "cookie_name": "child_token",
            },
            "shared": {"url": url, "parent": "public", "work_mode": "subapp"},
            "nested": {
                "url": url,
                "parent": "private",
                "work_mode": "subapp",
                "static_token": "nested",
            },
        }
        store = IngressStore()
        data = {"config": store, "panels": set()}
        await setup_domain(hass, data, CONFIG_SCHEMA({DOMAIN: panels}))
        hass.data[DOMAIN] = data
        view = IngressView(hass, store, async_get_clientsession(hass))

        async def handler(request):
            return await view._handle(request, **request.match_info)

        front = web.Application()
        front.router.add_route("*", "/api/ingress/{name}/{path:.*}", handler)
        client = await aiohttp_client(front, cookie_jar=aiohttp.DummyCookieJar())
        await hass.auth.async_create_user("Owner")
        user = await hass.auth.async_create_user("Reader")
        _, session = await login(hass, user)
        yield client, store, user, session, hits


def cookies(store, name, session):
    cfg = store.get(name)
    return {cfg.cookie_name: cfg.token["value"], "ha_ingress_session": session}


@pytest.mark.parametrize("name", ["private", "static", "nested", "child"])
@pytest.mark.parametrize("method", ["GET", "POST", "HEAD", "DELETE", "PUT", "PATCH"])
async def test_live_permissions(hass, proxy, name, method):
    client, store, user, session, hits = proxy
    url = f"/api/ingress/{name}/asset"

    async def request():
        async with client.request(
            method, url, cookies=cookies(store, name, session), allow_redirects=False
        ) as response:
            return response.status

    assert await request() == 403
    assert not hits
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    assert await request() == 200
    await hass.auth.async_update_user(user, group_ids=[])
    assert await request() == 403
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN], is_active=False)
    assert await request() == 403
    await hass.auth.async_remove_user(user)
    assert await request() == 403
    assert hits == ["/asset"]


@pytest.mark.parametrize("name", ["static", "private", "nested"])
async def test_session_required(hass, proxy, name):
    client, store, user, session, hits = proxy
    cfg = store.get(name)
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    store._user_tokens[session]["expire"] = 0
    for target in (name, cfg.token["value"]):
        url = f"/api/ingress/{target}/asset"
        for value in (session, ""):
            response = await client.get(
                url, cookies=cookies(store, name, value), allow_redirects=False
            )
            assert response.status == 302
            assert response.headers["Location"].startswith(f"/{cfg.entry}?")
            assert not response.cookies
    assert not hits


@pytest.mark.parametrize("name", ["private", "nested", "child"])
async def test_websocket_revocation(hass, proxy, name):
    client, store, user, session, hits = proxy
    url = f"/api/ingress/{name}/ws"
    headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies(store, name, session).items())}
    with pytest.raises(aiohttp.WSServerHandshakeError) as error:
        await client.ws_connect(url)
    assert error.value.status == 401
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    async with client.ws_connect(url, headers=headers) as ws:
        assert await ws.receive_str() == "connected"
        await hass.auth.async_update_user(user, group_ids=[])
        await ws.send_str("still open")
        assert await ws.receive_str() == "still open"
        with pytest.raises(aiohttp.WSServerHandshakeError) as error:
            await client.ws_connect(url, headers=headers)
        assert error.value.status == 403
    assert hits == ["/ws"]


async def test_wrong_route_and_lookup_failure(hass, proxy):
    client, store, _, session, hits = proxy
    url = "/api/ingress/private/"
    response = await client.get(
        url, cookies=cookies(store, "public", session), allow_redirects=False
    )
    assert response.status == 403
    with patch.object(hass.auth, "async_get_user", side_effect=RuntimeError):
        response = await client.get(url, cookies=cookies(store, "private", session))
        assert response.status == 500
    assert not hits


async def test_public_request_skips_user_lookup(hass, proxy):
    client, store, _, session, hits = proxy
    with patch.object(hass.auth, "async_get_user", side_effect=AssertionError):
        response = await client.get(
            "/api/ingress/public/", cookies=cookies(store, "public", session)
        )
        assert response.status == 200
    assert hits == ["/"]


async def test_auth_request_unchanged(hass, proxy):
    client, store, _, _, hits = proxy
    cfg = store.get("external")
    with patch.object(hass.auth, "async_get_user", side_effect=AssertionError):
        response = await client.get(
            "/api/ingress/_/auth",
            headers={"X-Ingress-Name": "external", "X-Original-URL": "https://example.org/"},
            cookies={cfg.cookie_name: cfg.token["value"]},
        )
        assert response.status == 200
    assert not hits


async def test_reload_recomputes_child_access(hass, proxy):
    client, store, _, _, hits = proxy
    panels = {
        "root": {"url": "http://example.org", "work_mode": "custom"},
        "public": {
            "url": str(store.get("public").origin),
            "static_token": "open",
            "parent": "root",
        },
    }
    for restricted in (True, False):
        panels["root"]["require_admin"] = restricted
        await setup_domain(hass, hass.data[DOMAIN], CONFIG_SCHEMA({DOMAIN: panels}))
        response = await client.get(
            "/api/ingress/public/", cookies={"ingress_token": "t-open"}, allow_redirects=False
        )
        assert response.status == (302 if restricted else 200)
    assert hits == ["/"]


async def test_admin_initialization_and_request(hass, proxy):
    client, store, user, session, hits = proxy
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    cfg = store.get("private")
    cfg.token["expire"] = 0
    original = cfg.token["value"]
    auth = {"ha_ingress_session": session}
    response = await client.get(
        f"/api/ingress/{original}/asset?q=1", cookies=auth, allow_redirects=False
    )
    assert response.status == 302
    assert response.headers["Location"] == "/api/ingress/private/asset?q=1"
    assert response.cookies[cfg.cookie_name].value != original
    auth[cfg.cookie_name] = response.cookies[cfg.cookie_name].value
    response = await client.get(response.headers["Location"], cookies=auth)
    assert response.status == 200
    assert hits == ["/asset"]


@pytest.mark.parametrize("event", ["logout", "expired", "demoted"])
async def test_denial_does_not_extend_session(hass, proxy, event):
    client, store, user, session, hits = proxy
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    entry = store._user_tokens[session]
    entry["expire"] -= 60
    expires = entry["expire"]
    refresh = hass.auth.async_get_refresh_token(entry["user_info"]["refresh_token_id"])
    if event == "logout":
        hass.auth.async_remove_refresh_token(refresh)
    elif event == "expired":
        refresh.expire_at = 1
    else:
        await hass.auth.async_update_user(user, group_ids=[])
    response = await client.get(
        "/api/ingress/static/", cookies=cookies(store, "static", session), allow_redirects=False
    )
    assert response.status == (403 if event == "demoted" else 302)
    assert entry["expire"] == expires
    assert not hits


async def test_unrestricted_dynamic_session(hass, proxy):
    client, store, _, session, hits = proxy
    with patch.object(hass.auth, "async_get_user", side_effect=AssertionError):
        for value, expected in (("", 302), (session, 200)):
            response = await client.get(
                "/api/ingress/shared/", cookies=cookies(store, "shared", value), allow_redirects=False
            )
            assert response.status == expected
    assert hits == ["/"]


@pytest.mark.parametrize("role", ["anonymous", "reader", "admin"])
@pytest.mark.parametrize("name", ["public", "private", "static"])
async def test_initial_cookies(hass, proxy, name, role):
    client, store, user, session, hits = proxy
    if role == "admin":
        await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    auth = {} if role == "anonymous" else {"ha_ingress_session": session}
    token = store.get(name).token["value"]
    with patch.object(hass.auth, "async_get_user", wraps=hass.auth.async_get_user) as lookup:
        response = await client.get(f"/api/ingress/{token}/", cookies=auth, allow_redirects=False)
        assert lookup.await_count == int(role != "anonymous")
    assert not hits
    if name != "public" and role != "admin":
        assert response.status == (302 if role == "anonymous" else 403)
        assert not response.cookies
        return
    assert response.status == 302
    assert response.headers["Location"] == f"/api/ingress/{name}/"
    headers = response.headers.getall("Set-Cookie")
    assert any(f"Path=/api/ingress/{name}/" in header for header in headers)
    if name == "public":
        assert any("Path=/api/ingress/shared/" in header for header in headers)
        assert any("Path=/api/ingress/child/" in header for header in headers) == (role == "admin")
    if name == "private":
        assert any("Path=/api/ingress/nested/" in header for header in headers)


async def test_child_without_cookie(hass, proxy):
    client, _, user, session, hits = proxy
    auth = {"ha_ingress_session": session}
    url = "/api/ingress/child/"
    response = await client.get(url, cookies=auth, allow_redirects=False)
    assert response.status == 403
    await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
    response = await client.get(url, cookies=auth, allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"].startswith("/public/child?")
    assert not hits

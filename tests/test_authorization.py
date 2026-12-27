"""Exercise Ingress permissions with Home Assistant accounts and sessions."""

from unittest.mock import Mock

import pytest

from custom_components.ingress.config import IngressStore
from custom_components.ingress.const import DOMAIN
from custom_components.ingress.websocket_api import handle_generate_token, handle_refresh_token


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

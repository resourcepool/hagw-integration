"""The caller's address reaches Home Assistant, or calls still work without it.

A local aiohttp server runs Home Assistant's own forwarded middleware, so the
tunnel is checked against the exact rules Home Assistant applies.
"""

from __future__ import annotations

from ipaddress import ip_network

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from homeassistant.components.http.forwarded import async_setup_forwarded
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from custom_components.ha_gateway import ISSUE_FORWARDING, loopback_logs_in, trust_loopback_proxy
from custom_components.ha_gateway import tunnel_pb2 as pb
from custom_components.ha_gateway.tunnel import TunnelClient

DOMAIN = "ha_gateway"
CALLER = "203.0.113.9"


async def local_home_assistant(use_x_forwarded_for: bool, trusted_proxies: list) -> TestServer:
    """A stand-in for the local instance: answers with the caller it sees."""

    async def whoami(request: web.Request) -> web.Response:
        return web.json_response({"remote": request.remote})

    app = web.Application()
    async_setup_forwarded(app, use_x_forwarded_for, trusted_proxies)
    app.router.add_get("/manifest.json", whoami)
    app.router.add_post("/api/google_assistant", whoami)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    return server


def client_for(hass: HomeAssistant, server: TestServer, **kwargs) -> TunnelClient:
    return TunnelClient(
        address="unused:443",
        token="unused",
        use_tls=False,
        local_url=str(server.make_url("")),
        session=async_create_clientsession(hass, auto_decompress=False),
        **kwargs,
    )


async def replay(client: TunnelClient) -> pb.HttpResponse:
    return await client._replay(  # noqa: SLF001
        pb.HttpRequest(id="1", method="POST", path="/api/google_assistant", remote_addr=CALLER, scheme="https", host="home.gw.test")
    )


async def test_loopback_trusted_at_runtime_passes_the_real_caller(hass: HomeAssistant) -> None:
    # As configured for a reverse proxy elsewhere: loopback is not in the list.
    proxies = [ip_network("10.0.0.0/8")]
    hass.http = type("HTTP", (), {"trusted_proxies": proxies})()
    server = await local_home_assistant(True, proxies)
    try:
        # Refused as configured...
        checked: list[bool] = []
        response = await replay(client_for(hass, server, forward_fallback=False, on_forwarding_checked=checked.append))
        assert response.status == 400 and checked == [False]

        # ...and accepted once the integration trusts loopback, with no restart.
        trust_loopback_proxy(hass)
        trust_loopback_proxy(hass)  # idempotent
        assert proxies == [ip_network("10.0.0.0/8"), ip_network("127.0.0.1/32"), ip_network("::1/128")]
        checked.clear()
        response = await replay(client_for(hass, server, on_forwarding_checked=checked.append))
        assert response.status == 200 and checked == [True]
        assert b'"remote": "203.0.113.9"' in response.body
    finally:
        await server.close()


async def test_falls_back_to_no_caller_address_when_proxies_are_off(hass: HomeAssistant) -> None:
    server = await local_home_assistant(False, [])
    try:
        checked: list[bool] = []
        client = client_for(hass, server, on_forwarding_checked=checked.append)
        for _ in range(2):
            response = await replay(client)
            assert response.status == 200 and b'"remote": "127.0.0.1"' in response.body
        assert checked == [False]  # asked once

        # Never when loopback signs in without a password: the call is refused instead.
        response = await replay(client_for(hass, server, forward_fallback=False))
        assert response.status == 400

        # Without forwarding asked for, nothing is probed and calls go through.
        response = await replay(client_for(hass, server, forward_client_ip=False, on_forwarding_checked=checked.append))
        assert response.status == 200 and checked == [False]
    finally:
        await server.close()


async def test_refused_forwarding_raises_a_repair(hass: HomeAssistant) -> None:
    """The integration's own wiring: a refusal creates the repair, acceptance clears it."""
    import custom_components.ha_gateway as integration

    captured = {}

    class Recorder(TunnelClient):
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            super().__init__(**kwargs)

        async def run(self) -> None:
            return

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "address": "unused:443",
            "token": "t",
            "use_tls": False,
            "local_url": "http://127.0.0.1:8123",
            "forward_client_ip": True,
        },
    )
    entry.add_to_hass(hass)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(integration, "TunnelClient", Recorder)
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert captured["forward_fallback"] is True
    captured["on_forwarding_checked"](False)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_FORWARDING)
    assert issue is not None and issue.translation_key == "forwarding_refused"
    captured["on_forwarding_checked"](True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_FORWARDING) is None
    assert not loopback_logs_in(hass)

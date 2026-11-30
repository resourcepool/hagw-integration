"""Home Assistant Gateway: replay calls captured by a public gateway on this instance."""

from __future__ import annotations

from ipaddress import ip_address, ip_network
import logging

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_ADDRESS,
    DOMAIN,
    CONF_FORWARD_CLIENT_IP,
    CONF_LOCAL_URL,
    CONF_TOKEN,
    CONF_USE_TLS,
    SIGNAL_STATE,
    VERSION,
)
from .tunnel import TunnelClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR]

# Where the integration replays calls from, with the default local URL.
_LOOPBACK = (ip_network("127.0.0.1/32"), ip_network("::1/128"))
ISSUE_FORWARDING = "forwarding_refused"

type GatewayConfigEntry = ConfigEntry[TunnelClient]


async def async_setup_entry(hass: HomeAssistant, entry: GatewayConfigEntry) -> bool:
    """Open the tunnel to the gateway.

    Setup does not wait for the gateway: the tunnel connects in the background
    and keeps reconnecting, so Home Assistant starts normally when the gateway
    or the internet is down. The connection sensor shows where it stands.
    """

    @callback
    def state_changed(connected: bool) -> None:
        async_dispatcher_send(hass, f"{SIGNAL_STATE}_{entry.entry_id}", connected)

    @callback
    def forwarding_checked(accepted: bool) -> None:
        if accepted:
            ir.async_delete_issue(hass, DOMAIN, ISSUE_FORWARDING)
            return
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_FORWARDING,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR if loopback_trusted_network else ir.IssueSeverity.WARNING,
            translation_key="forwarding_refused_blocked" if loopback_trusted_network else ISSUE_FORWARDING,
            learn_more_url="https://hagw.link/docs/home-assistant#http",
        )

    forward_client_ip = entry.data[CONF_FORWARD_CLIENT_IP]
    if forward_client_ip:
        trust_loopback_proxy(hass)
    # Replaying without the caller's address makes every call come from
    # loopback: never do that when loopback logs in without a password.
    loopback_trusted_network = loopback_logs_in(hass)

    @callback
    def token_rejected() -> None:
        # Asks the user for a new token (Settings > Devices & services).
        entry.async_start_reauth(hass)

    # Dedicated session: bodies must be relayed undecoded and one remote
    # caller's cookies must never leak into another caller's request.
    session = async_create_clientsession(
        hass, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()
    )
    client = TunnelClient(
        address=entry.data[CONF_ADDRESS],
        token=entry.data[CONF_TOKEN],
        use_tls=entry.data[CONF_USE_TLS],
        local_url=entry.data[CONF_LOCAL_URL],
        forward_client_ip=forward_client_ip,
        forward_fallback=not loopback_trusted_network,
        session=session,
        agent_version=VERSION,
        ha_version=HA_VERSION,
        on_state=state_changed,
        on_token_rejected=token_rejected,
        on_forwarding_checked=forwarding_checked,
    )
    entry.runtime_data = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Cancelled automatically when the entry is unloaded.
    entry.async_create_background_task(hass, client.run(), "ha_gateway tunnel")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GatewayConfigEntry) -> bool:
    """Close the tunnel (the background task is cancelled by the entry)."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


@callback
def trust_loopback_proxy(hass: HomeAssistant) -> None:
    """Let Home Assistant take the caller's address from the tunnel's calls.

    The integration replays calls from loopback with the real caller in
    X-Forwarded-For. Home Assistant reads its trusted proxies from a list it
    keeps for its lifetime, so adding loopback there takes effect at once,
    without editing configuration.yaml or restarting. It only matters when
    use_x_forwarded_for is on; otherwise Home Assistant refuses the header
    whatever the list says, and the tunnel falls back to replaying without it.
    """
    proxies = getattr(getattr(hass, "http", None), "trusted_proxies", None)
    if not isinstance(proxies, list):
        _LOGGER.debug("Home Assistant's trusted proxies are not reachable; leaving them as configured")
        return
    added = [
        network
        for network in _LOOPBACK
        if not any(network.version == proxy.version and network.subnet_of(proxy) for proxy in proxies)
    ]
    if added:
        proxies.extend(added)
        _LOGGER.info(
            "Trusting %s as a reverse proxy, so Home Assistant sees the real caller of gateway calls",
            ", ".join(str(network) for network in added),
        )


@callback
def loopback_logs_in(hass: HomeAssistant) -> bool:
    """Whether the trusted_networks login provider lets loopback in without a password."""
    loopback = ip_address("127.0.0.1")
    for provider in hass.auth.auth_providers:
        if provider.type != "trusted_networks":
            continue
        if any(loopback in network for network in getattr(provider, "trusted_networks", [])):
            return True
    return False

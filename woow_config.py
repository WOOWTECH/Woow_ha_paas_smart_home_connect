"""Validate the exact Smart Home configuration before passing it to a connector."""

from __future__ import annotations

import re

from . import const

# Match the original bytes emitted by smart_home_tunnel.connection_info and
# woow_tunnel_operator.build_client_config. A TOML round trip could silently
# accept alternate syntax or directives interpreted differently by the client.
# Only the staging server (not the proxy or public host) adds "stg-" to its name.
_CONFIG = re.compile(
    r'''serverAddr = "(?P<server>paas-(?P<stage>stg-)?(?P<home>sm-[0-9a-f]{8}-[0-9a-f]{8})\.(?P<domain>(?(stage)stg-sm|(?:wt-)?sm)\.woowtech\.io))"
serverPort = 443
auth\.method = "token"
auth\.token = "[A-Za-z0-9_=-]{16,256}"
transport\.protocol = "wss"
transport\.tcpMux = false
transport\.tls\.enable = true
transport\.tls\.useSystemCa = true
loginFailExit = false

\[\[proxies\]\]
name = "paas-(?P=home)"
type = "http"
subdomain = "paas-(?P=home)"
localIP = "127\.0\.0\.1"
localPort = 8123
requestHeaders\.set\.x-forwarded-proto = "https"
'''
)
# Production is moving from wt-sm to sm (woow-machines-operator#202). Accept both
# until every home has been migrated, then drop wt-sm.
_DOMAINS = {
    "https://stg.woowtech.io": ("stg-sm.woowtech.io",),
    "https://aiot.woowtech.io": ("sm.woowtech.io", "wt-sm.woowtech.io"),
}
_FIELDS = {"transport", "client_config", "server_addr", "server_port", "protocol", "public_url"}
_INVALID = "Invalid Woow Tunnel configuration"


def _match(client_config: str) -> re.Match[str]:
    match = _CONFIG.fullmatch(client_config) if type(client_config) is str else None
    if not match:
        raise ValueError(_INVALID)
    return match


def validate_config(client_config: str) -> None:
    """Allow only one canonical staging or production Smart Home proxy."""
    _match(client_config)


def validate_origin(base_url: str) -> None:
    """Do not send an authenticated pairing request to a different API."""
    if base_url != const.API_BASE_URL or base_url not in _DOMAINS:
        raise ValueError(_INVALID)


def validate_response(data: dict) -> dict:
    """Bind the six wire fields to each other and the configured OAuth origin."""
    if type(data) is not dict or data.keys() != _FIELDS:
        raise ValueError(_INVALID)
    match = _match(data["client_config"])
    if (
        match["domain"] not in _DOMAINS.get(const.API_BASE_URL, ())
        or data["transport"] != const.TRANSPORT_WOOW_TUNNEL
        or data["server_addr"] != match["server"]
        or type(data["server_port"]) is not int
        or data["server_port"] != 443
        or data["protocol"] != "wss"
        or data["public_url"] != f"https://paas-{match['home']}.{match['domain']}"
    ):
        raise ValueError(_INVALID)
    return data

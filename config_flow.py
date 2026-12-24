"""Config flow for Woow PaaS Smart Home integration."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import urlencode

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlowResult
from homeassistant.helpers import config_entry_oauth2_flow, http
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    AbstractOAuth2FlowHandler,
    async_oauth2_request,
)

from .api_client import (
    AlreadyBoundError,
    ApiError,
    AuthenticationError,
    InsufficientRoleError,
    api_error_for,
)
from .const import (
    API_BASE_URL,
    API_PATH_HOME,
    API_PATH_HOME_TUNNEL_TOKEN,
    API_PATH_ONBOARDING,
    API_PATH_ONBOARDING_OPTIONS,
    API_PATH_SA_ACCESS_TUNNEL_TOKEN,
    API_PATH_SA_WORKSPACE_ACCESSES,
    API_PATH_WORKSPACE_HOMES,
    CONF_HOME_ID,
    CONF_HOME_NAME,
    CONF_INSTANCE_LABEL,
    CONF_INSTANCE_UID,
    CONF_PRODUCT_TYPE,
    CONF_SERVICE_KIND,
    CONF_SUBDOMAIN,
    CONF_TRANSPORT,
    CONF_TUNNEL_ID,
    CONF_TUNNEL_TOKEN,
    CONF_WORKSPACE_ID,
    CONF_WORKSPACE_NAME,
    DEVICE_CODE_GRANT_TYPE,
    DOMAIN,
    ERR_ALREADY_BOUND,
    ERR_CANNOT_CONNECT,
    ERR_INSUFFICIENT_ROLE,
    ERR_INVALID_AUTH,
    ERR_NO_ACCESSES,
    ERR_UNKNOWN,
    OAUTH2_CLIENT_ID,
    OAUTH2_DEVICE_AUTHORIZATION,
    OAUTH2_ONBOARDING_SCOPES,
    OAUTH2_SCOPES,
    OAUTH2_TOKEN,
    PRODUCT_SECURITY_ACCESS,
    PRODUCT_SMART_HOME,
    SERVICE_REMOTE_ACCESS,
    SERVICE_REMOTE_ACCESS_MCP,
    TRANSPORT_CLOUDFLARE,
    TRANSPORT_WOOW_TUNNEL,
)
from .instance_identity import async_instance_identity
from .mcp_setup import mcp_supported
from .oauth2 import create_implementation
from .oauth_callback_view import async_register_woow_callback_view

_LOGGER = logging.getLogger(__name__)


def _request_user_agent() -> str:
    """Return the User-Agent of the request driving the current flow step."""
    if (req := http.current_request.get()) is None:
        return ""
    return req.headers.get("User-Agent", "")


def _is_companion_app(user_agent: str) -> bool:
    """Return True if the request comes from the HA Companion App WebView.

    The app's WebView UA carries ``Home Assistant/<version>`` (iOS additionally
    ``io.robbie.HomeAssistant``; Android additionally ``; wv``); a normal
    browser does not. The redirect/window.open web flow can't complete inside
    the app (HA-wide limitation, design §11), so app requests are routed to the
    device flow. Verify the real device UA via the async_step_user debug log
    before relying on this in production.
    """
    return "Home Assistant/" in user_agent


def _without_connector_secrets(data: dict[str, Any]) -> dict[str, Any]:
    """Keep connector credentials out of both selections and OAuth updates."""
    return {
        key: value for key, value in data.items()
        if key not in (CONF_TUNNEL_TOKEN, "client_config")
    }


def _transport(home: dict[str, Any]) -> str:
    """Only an omitted transport is compatible with the original protocol."""
    return home.get(CONF_TRANSPORT, TRANSPORT_CLOUDFLARE)


def _home_in_use(home: dict[str, Any]) -> bool:
    """Return True unless the service is known to be free.

    Free means unbound and without an attached connector. A platform that does not
    report these fields counts as in use: a service another installation may be
    running on must never be taken over without the user choosing it.
    """
    return home.get("binding_state") != "unbound" or bool(home.get("connector_count"))


def _home_option_label(home: dict[str, Any]) -> str:
    """Name a service in the selection list, including who is already using it."""
    if home.get("bound_instance_label"):
        suffix = f"（已連結：{home['bound_instance_label']}）"
    elif home.get("binding_state") in ("claimed", "legacy") or home.get("connector_count"):
        suffix = "（已有其他 Home Assistant 連線）"
    else:
        suffix = ""
    brand = " · Woow Tunnel" if _transport(home) == TRANSPORT_WOOW_TUNNEL else ""
    return home["name"] + brand + suffix


class ConfigFlow(AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Handle a config flow for Woow PaaS Smart Home."""

    DOMAIN = DOMAIN
    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        super().__init__()
        self._oauth_data: dict[str, Any] = {}
        self._workspaces: list[dict[str, Any]] = []
        self._homes: list[dict[str, Any]] = []
        self._accesses: list[dict[str, Any]] = []
        self._selected_workspace_id: int | None = None
        self._selected_workspace_name: str | None = None
        self._service_kind: str | None = None
        self._onboarding_task: asyncio.Task[None] | None = None
        self._onboarding_home: dict[str, Any] | None = None
        self._onboarding_error: str | None = None
        # True once the user picked the service from a list: the platform then lets a new
        # entry take over a service that an older installation still holds.
        self._claim_confirmed = False
        # Device flow (RFC 8628) state — used for HA Companion App onboarding.
        self._device_flow: dict[str, Any] | None = None
        self._device_token: dict[str, Any] | None = None
        self._device_login_task: asyncio.Task[None] | None = None
        _LOGGER.debug("ConfigFlow initialized for domain %s", DOMAIN)

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return _LOGGER

    @property
    def _requested_scopes(self) -> str:
        # Preserve Security Access reauth. Each new Smart Home flow requests
        # only its own read, tunnel and trial-provision permissions.
        return OAUTH2_SCOPES if self.source == SOURCE_REAUTH else OAUTH2_ONBOARDING_SCOPES

    @property
    def extra_authorize_data(self) -> dict:
        # Flow-local parameters; never mutate the shared OAuth implementation.
        data = {'scope': self._requested_scopes, 'ui_locales': 'zh-TW'}
        if self._service_kind:
            data['service_kind'] = self._service_kind
        return data

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Lazily register the PKCE OAuth implementation, then start the flow.

        HA only invokes ``async_setup`` for integrations referenced by YAML or
        with an existing config entry, so for first-time UI-driven setup the
        impl must be registered when the flow starts.
        """
        if not await config_entry_oauth2_flow.async_get_implementations(
            self.hass, self.DOMAIN
        ):
            config_entry_oauth2_flow.async_register_implementation(
                self.hass, self.DOMAIN, create_implementation(self.hass)
            )
        async_register_woow_callback_view(self.hass)
        if self.source != SOURCE_REAUTH and self._service_kind is None:
            if user_input is None:
                return self.async_show_form(
                    step_id='user',
                    data_schema=vol.Schema({vol.Required(CONF_SERVICE_KIND): vol.In({
                        SERVICE_REMOTE_ACCESS: '遠端存取',
                        SERVICE_REMOTE_ACCESS_MCP: '遠端存取＋MCP',
                    })}),
                )
            kind = user_input.get(CONF_SERVICE_KIND)
            if kind not in (SERVICE_REMOTE_ACCESS, SERVICE_REMOTE_ACCESS_MCP):
                return self.async_abort(reason=ERR_UNKNOWN)
            if kind == SERVICE_REMOTE_ACCESS_MCP and not mcp_supported():
                return self.async_abort(reason="mcp_ha_unsupported")
            self._service_kind = kind
            user_input = None
        # The redirect/window.open web flow can't complete inside the HA
        # Companion App (HA-wide limitation; design §11). Route the app to the
        # device flow (RFC 8628); browsers keep the web flow + branded callback.
        user_agent = _request_user_agent()
        _LOGGER.debug("async_step_user User-Agent: %s", user_agent)
        if _is_companion_app(user_agent):
            return await self.async_step_device()
        return await super().async_step_user(user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when the stored OAuth token is rejected.

        Triggered by ConfigEntryAuthFailed (e.g. a 401/403 from the API, or a
        token lacking a now-required scope). Re-running OAuth grants the current
        scope set; the existing entry's workspace/instance/tunnel data is kept.
        """
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauth, then re-run the OAuth authorize flow."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        # async_step_user lazily (re)registers the PKCE impl before delegating.
        return await self.async_step_user()

    async def async_oauth_create_entry(
        self, data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle OAuth2 completion.

        Normal flow: continue to workspace -> matching service -> setup.
        Reauth flow: only the token changed, so update the existing entry's data
        in place (preserving workspace/instance/tunnel keys) and reload.
        """
        _LOGGER.debug(
            "async_oauth_create_entry called; source: %s, data keys: %s, "
            "token keys: %s, token_type: %s, expires_in: %s",
            self.source,
            list(data.keys()),
            list(data["token"].keys()) if "token" in data else "<no token>",
            data.get("token", {}).get("token_type"),
            data.get("token", {}).get("expires_in"),
        )
        # OAuth cannot select a different transport or replace the installation UID.
        data = {
            "auth_implementation": data["auth_implementation"],
            "token": _without_connector_secrets(data["token"]),
        }
        if self.source == SOURCE_REAUTH:
            _LOGGER.debug("Reauth complete; refreshing token on existing entry")
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(),
                data_updates=data,
            )
        self._oauth_data = data
        return await self.async_step_select_workspace()

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Device Authorization Grant step (RFC 8628) for the Companion App.

        Requests a device/user code, shows a progress screen telling the user to
        open the verification URL and enter the code, and polls the token
        endpoint in the background until authorized. No redirect/window.open, so
        it completes inside the app WebView (unlike the web flow).
        """
        if self._device_flow is None:
            try:
                self._device_flow = await self._async_request_device_code()
            except (aiohttp.ClientError, ApiError, KeyError):
                _LOGGER.exception("Device authorization request failed")
                return self.async_abort(reason="device_authorization_failed")

        if self._device_login_task is None:
            self._device_login_task = self.hass.async_create_task(
                self._async_poll_device_token()
            )

        if self._device_login_task.done():
            if self._device_login_task.exception() is not None:
                return self.async_show_progress_done(next_step_id="device_failed")
            return self.async_show_progress_done(next_step_id="device_finish")

        return self.async_show_progress(
            step_id="device",
            progress_action="wait_for_device",
            description_placeholders={
                "url": self._device_flow["verification_uri"],
                "code": self._device_flow["user_code"],
            },
            progress_task=self._device_login_task,
        )

    async def async_step_device_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Resume the shared flow once the device token has been obtained.

        Reuses the web flow's completion path: reauth updates the existing entry,
        otherwise continue to workspace -> product -> instance selection.
        """
        return await self.async_oauth_create_entry(
            {"auth_implementation": DOMAIN, "token": self._device_token}
        )

    async def async_step_device_failed(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Abort after a failed / expired / denied device authorization."""
        return self.async_abort(reason="device_authorization_failed")

    async def _async_request_device_code(self) -> dict[str, Any]:
        """Start RFC 8628 device authorization; return device/user codes."""
        session = async_get_clientsession(self.hass)
        resp = await session.post(
            f"{API_BASE_URL}{OAUTH2_DEVICE_AUTHORIZATION}",
            data={"client_id": OAUTH2_CLIENT_ID, "scope": self._requested_scopes},
        )
        if resp.status != HTTPStatus.OK:
            raise ApiError(resp.status, "device_authorization_failed")
        data: dict[str, Any] = await resp.json()
        _LOGGER.debug(
            "Device authorization started; user_code=%s, verification_uri=%s",
            data.get("user_code"),
            data.get("verification_uri"),
        )
        return data

    async def _async_poll_device_token(self) -> None:
        """Poll the token endpoint until the user authorizes (or it fails).

        Honors RFC 8628 polling: ``authorization_pending`` keeps waiting,
        ``slow_down`` widens the interval, ``expired_token`` / ``access_denied``
        (or any unexpected error) stop with an error.
        """
        session = async_get_clientsession(self.hass)
        device_code: str = self._device_flow["device_code"]
        interval: int = int(self._device_flow.get("interval", 5))
        expires_in: int = int(self._device_flow.get("expires_in", 900))
        deadline = time.monotonic() + expires_in

        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            resp = await session.post(
                f"{API_BASE_URL}{OAUTH2_TOKEN}",
                data={
                    "grant_type": DEVICE_CODE_GRANT_TYPE,
                    "device_code": device_code,
                    "client_id": OAUTH2_CLIENT_ID,
                },
            )
            if resp.status == HTTPStatus.OK:
                token: dict[str, Any] = await resp.json()
                token["expires_at"] = time.time() + int(token["expires_in"])
                self._device_token = token
                return
            try:
                body = await resp.json()
            except (ValueError, aiohttp.ContentTypeError):
                body = {}
            error = body.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            # expired_token / access_denied / invalid_grant / unexpected -> stop
            raise ApiError(resp.status, error or "device_token_failed")

        raise ApiError(HTTPStatus.REQUEST_TIMEOUT, "expired_token")

    async def _async_api_request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make an authenticated API request using the OAuth2 token."""
        url = f"{API_BASE_URL}{path}"
        _LOGGER.debug("API request: %s %s", method, url)
        resp = await async_oauth2_request(
            self.hass, self._oauth_data["token"], method, url, **kwargs
        )
        _LOGGER.debug("API response: %s %s -> HTTP %s", method, url, resp.status)
        if resp.status in (HTTPStatus.OK, HTTPStatus.ACCEPTED):
            return await resp.json()

        # Extract error detail from response body
        error_code = ""
        parsed: dict[str, Any] | None = None
        try:
            body = await resp.json()
            if isinstance(body, dict):
                parsed = body
                error_code = body.get("error", "")
                detail = body.get("detail", error_code)
            else:
                detail = ""
        except (ValueError, aiohttp.ContentTypeError):
            detail = await resp.text()

        message = f"{resp.status} {detail}" if detail else str(resp.status)
        raise api_error_for(resp.status, error_code, message, parsed)

    async def async_step_select_workspace(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle workspace selection step."""
        errors: dict[str, str] = {}

        if user_input is not None and "workspace" in user_input:
            selected = user_input["workspace"]
            self._selected_workspace_id = None
            self._selected_workspace_name = None
            self._onboarding_home = None
            self._claim_confirmed = False
            _LOGGER.debug("User selected workspace: %s", selected)
            for ws in self._workspaces:
                if str(ws["id"]) == selected:
                    self._selected_workspace_id = ws["id"]
                    self._selected_workspace_name = ws["name"]
                    break
            if self._selected_workspace_id is None:
                return self.async_abort(reason=ERR_INSUFFICIENT_ROLE)
            return await self.async_step_select_home()

        # Fetch workspaces from API
        _LOGGER.debug("Fetching workspaces from API")
        try:
            query = urlencode({'service_kind': self._service_kind})
            data = await self._async_api_request('GET', f'{API_PATH_ONBOARDING_OPTIONS}?{query}')
            self._workspaces = data["workspaces"]
            _LOGGER.debug("Fetched %d workspace(s)", len(self._workspaces))
        except AuthenticationError:
            _LOGGER.warning("Authentication failed while fetching workspaces")
            errors["base"] = ERR_INVALID_AUTH
            return self.async_abort(reason=errors["base"])
        except (ApiError, aiohttp.ClientError):
            _LOGGER.exception("Failed to fetch workspaces")
            errors["base"] = ERR_CANNOT_CONNECT
            return self.async_abort(reason=errors["base"])
        except Exception:
            _LOGGER.exception("Unexpected error fetching workspaces")
            errors["base"] = ERR_UNKNOWN
            return self.async_abort(reason=errors["base"])

        if not self._workspaces:
            if data.get('has_memberships'):
                return self.async_abort(reason=ERR_INSUFFICIENT_ROLE)
            return await self.async_step_onboarding()

        if len(self._workspaces) == 1:
            ws = self._workspaces[0]
            self._selected_workspace_id = ws['id']
            self._selected_workspace_name = ws['name']
            return await self.async_step_select_home()

        # Multiple workspaces require an explicit choice.
        workspace_options = {
            str(ws["id"]): ws["name"] for ws in self._workspaces
        }
        return self.async_show_form(
            step_id="select_workspace",
            data_schema=vol.Schema(
                {vol.Required("workspace"): vol.In(workspace_options)}
            ),
            errors=errors,
        )

    async def async_step_select_product(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle product-type selection (Smart Home or Security Access)."""
        if user_input is not None and "product" in user_input:
            product = user_input["product"]
            _LOGGER.debug("User selected product: %s", product)
            if product == PRODUCT_SECURITY_ACCESS:
                return await self.async_step_select_access()
            return await self.async_step_select_home()

        product_options = {
            PRODUCT_SMART_HOME: "Smart Home",
            PRODUCT_SECURITY_ACCESS: "Security Access",
        }
        return self.async_show_form(
            step_id="select_product",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "product", default=PRODUCT_SMART_HOME
                    ): vol.In(product_options)
                }
            ),
        )

    async def _async_home_options(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        """Keep only eligible homes and resolve their immutable tunnel types."""
        homes = [_without_connector_secrets(row) for row in result["homes"]]
        # The service-first options DTO omits transport, even on Woow homes.
        # Join by ID without expanding the workspace's role/plan-filtered choices.
        # Old untyped options and catalog rows without transport retain CF.
        missing = [h for h in homes if CONF_TRANSPORT not in h]
        if missing and ("service_kind" in result or any("service_kind" in h for h in missing)):
            path = API_PATH_WORKSPACE_HOMES.format(workspace_id=self._selected_workspace_id)
            catalog = await self._async_api_request("GET", path)
            by_id = {row["id"]: row for row in catalog["homes"]}
            for home in missing:
                row = by_id.get(home["id"])
                if row is None:
                    raise ApiError(409, "home_unavailable")
                home[CONF_TRANSPORT] = _transport(row)
                if row.get(CONF_SUBDOMAIN):
                    home[CONF_SUBDOMAIN] = row[CONF_SUBDOMAIN]
        return homes

    async def async_step_select_home(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle smart home selection step."""
        errors: dict[str, str] = {}

        if user_input is not None and "home" in user_input:
            selected = user_input["home"]
            _LOGGER.debug("User selected home: %s", selected)
            for home in self._homes:
                if str(home["id"]) == selected:
                    self._onboarding_home = home
                    self._claim_confirmed = True
                    if _transport(home) != TRANSPORT_CLOUDFLARE:
                        return await self.async_step_onboarding_finish()
                    return await self.async_step_onboarding()
            errors["base"] = ERR_CANNOT_CONNECT

        if not errors:
            self._onboarding_home = None
            self._claim_confirmed = False
            _LOGGER.debug(
                "Fetching homes for workspace_id=%s", self._selected_workspace_id
            )
            try:
                query = urlencode({'service_kind': self._service_kind,
                                   'workspace_id': self._selected_workspace_id})
                path = f'{API_PATH_ONBOARDING_OPTIONS}?{query}'
                data = await self._async_api_request("GET", path)
                self._homes = await self._async_home_options(data)
                _LOGGER.debug("Fetched %d home(s)", len(self._homes))
            except InsufficientRoleError:
                return self.async_abort(reason=ERR_INSUFFICIENT_ROLE)
            except AuthenticationError:
                _LOGGER.warning("Authentication failed while fetching homes")
                errors["base"] = ERR_INVALID_AUTH
            except (ApiError, aiohttp.ClientError, TimeoutError):
                _LOGGER.warning("Failed to fetch homes")
                errors["base"] = ERR_CANNOT_CONNECT
            except Exception:
                _LOGGER.exception("Unexpected error fetching homes")
                errors["base"] = ERR_UNKNOWN

        if errors:
            return self.async_abort(reason=errors["base"])

        if not self._homes:
            return await self.async_step_onboarding()

        if (
            len(self._homes) == 1
            and _transport(self._homes[0]) == TRANSPORT_CLOUDFLARE
            and not _home_in_use(self._homes[0])
        ):
            self._onboarding_home = self._homes[0]
            return await self.async_step_onboarding()

        return self._show_home_picker()

    def _show_home_picker(self) -> ConfigFlowResult:
        """Woow pairing always starts with a deliberate choice of home."""
        home_options = {
            str(home['id']): _home_option_label(home) for home in self._homes
        }
        return self.async_show_form(
            step_id="select_home",
            data_schema=vol.Schema(
                {vol.Required("home"): vol.In(home_options)}
            ),
        )

    async def async_step_onboarding(self, user_input=None) -> ConfigFlowResult:
        """Create missing records and wait for setup without blocking the UI."""
        if self._onboarding_task is None:
            self._onboarding_task = self.hass.async_create_task(self._async_onboard())
        if self._onboarding_task.done():
            try:
                self._onboarding_task.result()
            except InsufficientRoleError:
                self._onboarding_error = ERR_INSUFFICIENT_ROLE
            except AuthenticationError:
                self._onboarding_error = ERR_INVALID_AUTH
            except (ApiError, aiohttp.ClientError, TimeoutError) as err:
                # str(), never repr(): the repr of an aiohttp response error holds
                # the request headers, and the access token with them.
                _LOGGER.warning(
                    'Setup did not finish: %s: %s', type(err).__name__, str(err)[:200])
                self._onboarding_error = 'onboarding_failed'
            except Exception:
                # Malformed replies and anything else: the progress step must
                # still end, or the dialog spins.
                _LOGGER.exception('Unexpected error during onboarding')
                self._onboarding_error = ERR_UNKNOWN
            # A progress step may only end in "progress done": aborting here drops
            # the flow without telling the frontend, which then spins forever.
            return self.async_show_progress_done(next_step_id='onboarding_finish')
        return self.async_show_progress(
            step_id='onboarding', progress_action='prepare_service',
            progress_task=self._onboarding_task,
        )

    async def _async_onboard(self) -> None:
        if self._onboarding_home is None:
            # The connector runs beside HA. Its origin port is HA's listener,
            # which can differ from the browser's public proxy port or 8123.
            ha_port = getattr(getattr(self.hass, 'http', None), 'server_port', 8123)
            if type(ha_port) is not int or not 1 <= ha_port <= 65535:
                ha_port = 8123
            result = await self._async_api_request('POST', API_PATH_ONBOARDING, json={
                'service_kind': self._service_kind,
                'workspace_id': self._selected_workspace_id,
                'ha_port': ha_port,
            })
            workspace = result['workspace']
            self._selected_workspace_id = workspace['id']
            self._selected_workspace_name = workspace['name']
            self._homes = await self._async_home_options(result)
            # A concurrent request may have created several choices. Let the
            # user choose; never claim an arbitrary existing service.
            if len(self._homes) != 1:
                return
            self._onboarding_home = self._homes[0]
        home = self._onboarding_home
        transport = _transport(home)
        # A Woow Tunnel home that was just ordered is not set up yet: the platform
        # answers the order first. Judged by that answer, the first pairing would
        # always be refused as not ready, so wait here too (but never "prepare").
        if transport != TRANSPORT_CLOUDFLARE and not (
            transport == TRANSPORT_WOOW_TUNNEL
            and home.get('state') in ('pending', 'provisioning')
        ):
            return
        if (home.get('subscription') or {}).get('trial_expired'):
            return  # The next step explains paid activation without reconnecting.
        if transport == TRANSPORT_CLOUDFLARE:
            await self._async_api_request(
                'POST', f"{API_PATH_ONBOARDING}/homes/{home['id']}/prepare")
        async with asyncio.timeout(300):
            while True:
                path = API_PATH_HOME.format(home_id=home["id"])
                result = await self._async_api_request("GET", path)
                ready = result["home"]
                if (
                    ready["id"] != home["id"]
                    or ready.get("workspace_id", self._selected_workspace_id)
                    != self._selected_workspace_id
                ):
                    raise ApiError(409, "home_mismatch")
                if _transport(ready) != transport or ready["state"] == "active":
                    self._onboarding_home = _without_connector_secrets(ready)
                    return
                if ready['state'] in ('suspended', 'deleting'):
                    raise ApiError(409, 'service_unavailable')
                if ready['state'] == 'error' and not ready.get('setup_requested'):
                    raise ApiError(409, 'setup_failed')
                await asyncio.sleep(2)

    async def async_step_onboarding_finish(self, user_input=None) -> ConfigFlowResult:
        self._onboarding_task = None
        if self._onboarding_error:
            return self.async_abort(reason=self._onboarding_error)
        if self._onboarding_home is None:
            return await self.async_step_select_home()
        home = self._onboarding_home
        transport = _transport(home)
        if transport not in (TRANSPORT_CLOUDFLARE, TRANSPORT_WOOW_TUNNEL):
            return self.async_abort(reason="unsupported_transport")
        if (home.get("subscription") or {}).get("trial_expired"):
            return self.async_abort(reason="trial_expired")
        if transport == TRANSPORT_WOOW_TUNNEL:
            if not self._claim_confirmed:
                # A concurrent subscription can appear during legacy onboarding.
                self._homes = [home]
                return self._show_home_picker()
            if (
                _home_in_use(home)
                or home.get("binding_conflict")
                or home.get("woow_revoke_pending")
            ):
                return self.async_abort(reason="woow_bound")
            if home.get("state") != "active":
                return self.async_abort(reason="woow_not_ready")
        return await self._async_create_entry(
            product_type=PRODUCT_SMART_HOME,
            instance_id=home["id"],
            instance_name=home["name"],
        )

    async def async_step_select_access(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle security access selection step (mirrors select_home)."""
        errors: dict[str, str] = {}

        if user_input is not None and "access" in user_input:
            selected = user_input["access"]
            _LOGGER.debug("User selected access: %s", selected)
            for access in self._accesses:
                if str(access["id"]) == selected:
                    self._claim_confirmed = True
                    return await self._async_create_entry(
                        product_type=PRODUCT_SECURITY_ACCESS,
                        instance_id=access["id"],
                        instance_name=access["name"],
                    )
            errors["base"] = ERR_CANNOT_CONNECT

        if not errors:
            _LOGGER.debug(
                "Fetching accesses for workspace_id=%s",
                self._selected_workspace_id,
            )
            try:
                path = API_PATH_SA_WORKSPACE_ACCESSES.format(
                    workspace_id=self._selected_workspace_id
                )
                data = await self._async_api_request("GET", path)
                self._accesses = data["accesses"]
                _LOGGER.debug("Fetched %d access(es)", len(self._accesses))
            except AuthenticationError:
                _LOGGER.warning("Authentication failed while fetching accesses")
                errors["base"] = ERR_INVALID_AUTH
            except (ApiError, aiohttp.ClientError):
                _LOGGER.exception("Failed to fetch accesses")
                errors["base"] = ERR_CANNOT_CONNECT
            except Exception:
                _LOGGER.exception("Unexpected error fetching accesses")
                errors["base"] = ERR_UNKNOWN

        if errors:
            return self.async_abort(reason=errors["base"])

        if not self._accesses:
            return self.async_abort(reason=ERR_NO_ACCESSES)

        # Always show the list so the user explicitly picks which security
        # access to create an entry for, even when only one exists.
        access_options = {
            str(access["id"]): access["name"] for access in self._accesses
        }
        return self.async_show_form(
            step_id="select_access",
            data_schema=vol.Schema(
                {vol.Required("access"): vol.In(access_options)}
            ),
            errors=errors,
        )

    async def _async_create_entry(
        self,
        *,
        product_type: str,
        instance_id: int,
        instance_name: str,
    ) -> ConfigFlowResult:
        """Save a Woow identity for setup, or claim a legacy tunnel token."""
        is_sa = product_type == PRODUCT_SECURITY_ACCESS
        # Namespace the SA unique_id so an access and a home with the same numeric
        # id never collide. Smart home keeps its plain id for backward compat.
        unique_id = f"sa_{instance_id}" if is_sa else str(instance_id)
        home = None if is_sa else self._onboarding_home
        if home and home["id"] != instance_id:
            return self.async_abort(reason=ERR_CANNOT_CONNECT)
        transport = _transport(home or {})
        if transport not in (TRANSPORT_CLOUDFLARE, TRANSPORT_WOOW_TUNNEL):
            return self.async_abort(reason="unsupported_transport")

        _LOGGER.debug(
            "Creating config entry: product=%s, instance_id=%s, name=%s",
            product_type,
            instance_id,
            instance_name,
        )
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()

        this_uid, this_label = await async_instance_identity(self.hass)
        data: dict[str, Any] = {
            **self._oauth_data,
            CONF_WORKSPACE_ID: self._selected_workspace_id,
            CONF_WORKSPACE_NAME: self._selected_workspace_name,
            CONF_PRODUCT_TYPE: product_type,
            CONF_HOME_ID: instance_id,
            CONF_HOME_NAME: instance_name,
            CONF_INSTANCE_UID: this_uid,
            CONF_INSTANCE_LABEL: this_label,
        }
        if not is_sa:
            data[CONF_SERVICE_KIND] = self._service_kind or SERVICE_REMOTE_ACCESS
        if transport == TRANSPORT_WOOW_TUNNEL:
            if not isinstance(this_uid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", this_uid):
                return self.async_abort(reason=ERR_UNKNOWN)
            # Only async_setup_entry pairs this home and receives its configuration.
            data[CONF_TRANSPORT] = transport
            if home and home.get(CONF_SUBDOMAIN):
                data[CONF_SUBDOMAIN] = home[CONF_SUBDOMAIN]
            return self.async_create_entry(
                title=instance_name, data=data, description_placeholders={"name": instance_name}
            )

        _LOGGER.debug("Fetching tunnel token for %s %s", product_type, instance_id)
        # `new_entry`: this claim comes from the setup flow, not from an entry that is
        # restarting or upgrading; `confirmed`: the user picked this service from a list.
        # The platform only refuses a new entry over a service an older installation
        # holds (one that cannot say who it is) when it was not confirmed.
        identity = urlencode({
            "instance_uid": this_uid, "instance_label": this_label,
            "new_entry": 1, "confirmed": int(self._claim_confirmed),
        })
        try:
            if is_sa:
                path = API_PATH_SA_ACCESS_TUNNEL_TOKEN.format(access_id=instance_id)
            else:
                path = API_PATH_HOME_TUNNEL_TOKEN.format(home_id=instance_id)
            tunnel_data = await self._async_api_request("GET", f"{path}?{identity}")
            if not tunnel_data.get('tunnel_token') or not tunnel_data.get('tunnel_id'):
                raise ApiError(503, 'tunnel_not_ready')
            _LOGGER.debug(
                "Tunnel token fetched; tunnel_id=%s, subdomain=%s",
                tunnel_data.get("tunnel_id"),
                tunnel_data.get("subdomain"),
            )
        except AlreadyBoundError as err:
            # 平台已經把這個家綁給另一台 HA。這裡**不能**往下建 entry：entry 一
            # 建起來就會起 cloudflared，變成第二個接上同一條 tunnel 的 connector
            # ——使用者的對外網址會隨機連到錯的機器（#31）。
            _LOGGER.warning(
                "%s %s is already bound to another Home Assistant installation "
                "(%s); refusing to create a second binding",
                product_type, instance_id, err.bound_to or "unknown",
            )
            return self.async_abort(
                reason=ERR_ALREADY_BOUND,
                description_placeholders={
                    "bound_to": err.bound_to or "?",
                    "bound_at": err.bound_at or "?",
                },
            )
        except InsufficientRoleError:
            # 成員看得到清單，但 tunnel token 只給 owner／admin；重新授權修不好。
            # 這裡和本檔其他錯誤一律用 abort 而不是「空欄位表單＋errors」：HA 前端
            # 在 data_schema 為空時不顯示 base 錯誤，使用者只會看到一個沒有任何
            # 說明的「傳送」按鈕（2026-10-01 正式站實測）。
            _LOGGER.warning(
                "User is not an owner/admin of workspace %s; cannot fetch the "
                "tunnel token for %s %s",
                self._selected_workspace_id,
                product_type,
                instance_id,
            )
            return self.async_abort(reason=ERR_INSUFFICIENT_ROLE)
        except AuthenticationError:
            _LOGGER.warning("Authentication failed while fetching tunnel token")
            return self.async_abort(reason=ERR_INVALID_AUTH)
        except (ApiError, aiohttp.ClientError):
            _LOGGER.exception("Failed to fetch tunnel token")
            return self.async_abort(reason=ERR_CANNOT_CONNECT)
        except Exception:
            _LOGGER.exception("Unexpected error fetching tunnel token")
            return self.async_abort(reason=ERR_UNKNOWN)

        data[CONF_TUNNEL_TOKEN] = tunnel_data["tunnel_token"]
        data[CONF_TUNNEL_ID] = tunnel_data["tunnel_id"]
        # Security Access tunnel-token carries no subdomain; the hostname(s) are
        # derived live from the access routes by the coordinator.
        if not is_sa:
            data[CONF_SUBDOMAIN] = tunnel_data["subdomain"]

        # strings.json 的 create_entry.default 是 "Successfully connected to {name}"；
        # 不帶 placeholder 時 HA 前端的 formatjs 會把成功訊息換成 MISSING_VALUE 錯誤。
        return self.async_create_entry(
            title=instance_name,
            data=data,
            description_placeholders={"name": instance_name},
        )

"""The onboarding progress step, driven by Home Assistant's own flow manager.

The other flow tests call the step methods on a mocked hass, which skips HA's
rule that a progress step may only be followed by "progress done". Here only the
platform's HTTP replies are faked.
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.core import callback
from homeassistant.data_entry_flow import EVENT_DATA_ENTRY_FLOW_PROGRESSED
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.woow_paas_smart_home import config_flow as cf
from custom_components.woow_paas_smart_home.const import API_BASE_URL, DOMAIN

ORDER = {"id": 3, "name": "Home", "state": "pending", "binding_state": "unbound",
         "service_kind": "remote_access", "connector_count": 0}
# Detail replies. Only a Woow Tunnel home carries "transport".
CLOUDFLARE = {**ORDER, "workspace_id": 2, "setup_requested": True}
WOOW = {**CLOUDFLARE, "transport": "woow_tunnel", "subdomain": "demo"}
ACTIVE = {**WOOW, "state": "active", "setup_requested": False}
FAILED = {"state": "error", "setup_requested": False}
ABORT_TEXTS = json.loads(
    (Path(__file__).resolve().parents[1] / "strings.json").read_text(encoding="utf-8")
)["config"]["abort"]


class Reply:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def json(self):
        return self._body


class FastAsyncio:
    """config_flow's view of asyncio: short naps and a limit a test can shorten."""

    def __init__(self):
        self.limit, self.limits, self.naps = 30, [], []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds):
        self.naps.append(seconds)
        await asyncio.sleep(0.001)

    def timeout(self, seconds):
        self.limits.append(seconds)
        return asyncio.timeout(self.limit)


class Platform:
    """A new member with no workspace; ``details`` answer the polls, the last repeats."""

    def __init__(self):
        self.woow = True
        self.order = None
        self.details = [WOOW]
        self.calls = []

    async def request(self, _hass, _token, method, url, **_kwargs):
        path = url.removeprefix(API_BASE_URL)
        self.calls.append((method, path))
        assert len(self.calls) < 500, "runaway polling"
        await asyncio.sleep(0)  # real I/O suspends, so the progress screen shows
        if path.startswith("/api/smarthome/onboarding/options"):
            return Reply(200, {"workspaces": [], "has_memberships": False})
        if path == "/api/smarthome/onboarding":
            return self.order or Reply(202, {
                "created": True, "workspace": {"id": 2, "name": "W"}, "homes": [ORDER]})
        if path == "/api/smarthome/workspaces/2/homes":
            row = {"id": 3, "state": "pending", "subdomain": "demo"}
            if self.woow:
                row["transport"] = "woow_tunnel"
            return Reply(200, {"homes": [row]})
        if path == "/api/smarthome/onboarding/homes/3/prepare":
            return Reply(202, {"home": ORDER})
        assert path == "/api/smarthome/homes/3", path
        detail = self.details.pop(0) if len(self.details) > 1 else self.details[0]
        if isinstance(detail, Exception):
            raise detail
        return detail if isinstance(detail, Reply) else Reply(200, {"home": detail})


@pytest.fixture
def platform(hass, enable_custom_integrations, monkeypatch):
    fake = Platform()

    async def signed_in(flow, user_input=None):
        flow._service_kind = "remote_access"
        return await flow.async_oauth_create_entry(
            {"auth_implementation": DOMAIN, "token": {"access_token": "x"}})

    fake.asyncio = FastAsyncio()
    monkeypatch.setattr(cf, "asyncio", fake.asyncio)
    monkeypatch.setattr(cf.ConfigFlow, "async_step_user", signed_in)
    monkeypatch.setattr(cf, "async_oauth2_request", fake.request)
    return fake


async def _wait_screen(hass):
    """Start the flow and return its id and the "move on" events of the dialog."""
    told = []

    @callback
    def seen(event):
        told.append(event)

    hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, seen)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert (result["type"], result["progress_action"]) == ("progress", "prepare_service")
    return result["flow_id"], told


async def _after_the_wait(hass, flow_id, told):
    await hass.async_block_till_done()
    assert told, "the dialog is never told to move on (endless spinner)"
    return await hass.config_entries.flow.async_configure(flow_id)


async def _assert_message(hass, reason):
    result = await _after_the_wait(hass, *await _wait_screen(hass))
    assert (result["type"], result.get("reason")) == ("abort", reason)
    assert reason in ABORT_TEXTS
    assert not hass.config_entries.async_entries(DOMAIN)
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.parametrize(("details", "expected"), [
    pytest.param([WOOW, ACTIVE], "select_home", id="ready"),
    pytest.param([{**WOOW, **FAILED}], "onboarding_failed", id="setup failed"),
    pytest.param([{**WOOW, "state": "suspended"}], "onboarding_failed", id="suspended"),
    pytest.param([{**WOOW, "state": "deleting"}], "onboarding_failed", id="deleting"),
    pytest.param([{**WOOW, "workspace_id": 9}], "onboarding_failed", id="another workspace"),
    pytest.param([{**WOOW, "id": 4}], "onboarding_failed", id="another home"),
    pytest.param([WOOW, Reply(502, {"error": "bad_gateway"})],
                 "onboarding_failed", id="one 502"),
    pytest.param([WOOW, aiohttp.ClientConnectionError()],
                 "onboarding_failed", id="disconnected"),
    pytest.param([WOOW, Reply(401, {})], "invalid_auth", id="login revoked"),
    pytest.param([WOOW, Reply(403, {"error": "insufficient_role"})],
                 "insufficient_role", id="role removed"),
    pytest.param([Reply(200, {})], "unknown", id="malformed reply"),
    pytest.param([RuntimeError("unforeseen")], "unknown", id="unexpected error"),
])
async def test_frontend_is_told_how_the_wait_ended(
    hass, platform, monkeypatch, details, expected
):
    platform.details = list(details)
    if expected != "select_home":
        await _assert_message(hass, expected)
        return
    monkeypatch.setattr(cf, "async_instance_identity",
                        AsyncMock(return_value=("ha_01-2", "HA")))
    monkeypatch.setattr("custom_components.woow_paas_smart_home.async_setup_entry",
                        AsyncMock(return_value=True))
    flow_id, told = await _wait_screen(hass)
    result = await _after_the_wait(hass, flow_id, told)
    assert result["step_id"] == expected
    done = await hass.config_entries.flow.async_configure(flow_id, {"home": "3"})
    assert (done["type"], done["data"]["transport"]) == ("create_entry", "woow_tunnel")


async def test_a_wait_that_runs_out_of_time_says_so(hass, platform):
    platform.asyncio.limit = 0.05
    await _assert_message(hass, "onboarding_failed")
    assert platform.asyncio.limits == [300]  # five minutes in real use
    assert set(platform.asyncio.naps) == {2}  # one poll every two seconds


async def test_a_refused_order_says_so(hass, platform):
    """Also broken in 0.4.20, whatever the transport."""
    platform.order = Reply(503, {"error": "trial_unavailable"})
    await _assert_message(hass, "onboarding_failed")


async def test_a_failed_cloudflare_setup_says_so(hass, platform):
    """Also broken in 0.4.20."""
    platform.woow = False
    platform.details = [CLOUDFLARE, {**CLOUDFLARE, **FAILED}]
    await _assert_message(hass, "onboarding_failed")
    assert ("POST", "/api/smarthome/onboarding/homes/3/prepare") in platform.calls


async def test_closing_the_dialog_stops_the_polling(hass, platform):
    flow_id, _told = await _wait_screen(hass)
    for _ in range(1000):
        if len(platform.calls) >= 6:
            break
        await asyncio.sleep(0.001)
    assert len(platform.calls) >= 6, "it never started polling"
    hass.config_entries.flow.async_abort(flow_id)
    await hass.async_block_till_done()
    asked = len(platform.calls)
    await asyncio.sleep(0.02)
    assert len(platform.calls) == asked


async def test_a_cancelled_wait_is_not_reported_as_a_failed_setup(hass, platform):
    flow_id, _told = await _wait_screen(hass)
    flow = hass.config_entries.flow._progress[flow_id]
    task = flow._onboarding_task
    task.cancel()
    while not task.done():
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await hass.config_entries.flow.async_configure(flow_id)
    assert flow._onboarding_error is None
    hass.config_entries.flow.async_abort(flow_id)


async def test_an_unforeseen_error_is_logged(hass, platform, caplog):
    platform.details = [RuntimeError("unforeseen")]
    result = await _after_the_wait(hass, *await _wait_screen(hass))
    assert result["reason"] == "unknown"
    assert "Unexpected error during onboarding" in caplog.text


async def test_the_log_names_a_failed_wait_but_never_the_token(hass, platform, caplog):
    """An aiohttp error carries the request it failed on, token included."""
    url = URL(f"{API_BASE_URL}/api/smarthome/homes/3")
    headers = CIMultiDictProxy(CIMultiDict({"Authorization": "Bearer SYNTHETIC-TOKEN"}))
    platform.details = [aiohttp.ContentTypeError(
        aiohttp.RequestInfo(url, "GET", headers, url), (), status=200,
        message="unexpected mimetype: text/html")]
    await _assert_message(hass, "onboarding_failed")
    assert "Setup did not finish: ContentTypeError: 200" in caplog.text
    assert "SYNTHETIC-TOKEN" not in caplog.text

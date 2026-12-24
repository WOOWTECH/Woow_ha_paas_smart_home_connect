"""Smart Home selection is read-only for Woow. Setup owns the actual pairing."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from custom_components.woow_paas_smart_home import config_flow as cf
from custom_components.woow_paas_smart_home.const import (
    CONF_INSTANCE_UID,
    CONF_TRANSPORT,
    DOMAIN,
    PRODUCT_SMART_HOME,
    TRANSPORT_WOOW_TUNNEL,
)

OPTIONS = "/api/smarthome/onboarding/options?service_kind=remote_access&workspace_id=2"
LIST = "/api/smarthome/workspaces/2/homes"
HOME = {
    "id": 3, "name": "Home", "state": "active", "binding_state": "unbound",
    "service_kind": "remote_access", "connector_count": 0,
}
WOOW = {**HOME, "transport": "woow_tunnel", "subdomain": "demo"}


@pytest.fixture
def flow(monkeypatch):
    flow = cf.ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {"source": "user"}
    flow._selected_workspace_id = 2
    flow._selected_workspace_name = "Workspace"
    flow._service_kind = "remote_access"
    flow._oauth_data = {"auth_implementation": DOMAIN, "token": {"access_token": "oauth"}}
    monkeypatch.setattr(cf, "async_instance_identity", AsyncMock(return_value=("ha_01-2", "Home HA")))
    monkeypatch.setattr(flow, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(flow, "_abort_if_unique_id_configured", MagicMock())
    monkeypatch.setattr(flow, "_async_api_request", AsyncMock())
    return flow


async def test_join_scoped_options_with_transport_and_select_woow(flow):
    """The current options DTO lacks transport, the workspace list includes other plans."""
    flow._async_api_request.side_effect = [
        {"homes": [HOME, {**HOME, "id": 4, "name": "Other"}], "service_kind": "remote_access"},
        {"homes": [{**WOOW, "client_config": "private", "tunnel_token": "private"},
                   {"id": 4}, {**WOOW, "id": 5}]},
    ]
    result = await flow.async_step_select_home()
    assert result["step_id"] == "select_home"
    labels = next(iter(result["data_schema"].schema.values())).container
    assert set(labels) == {"3", "4"}
    assert "Woow Tunnel" in labels["3"]
    assert "private" not in repr(labels)
    entry = await flow.async_step_select_home({"home": "3"})
    assert entry["title"] == "Home"
    assert entry["description_placeholders"] == {"name": "Home"}
    data = entry["data"]
    assert data[CONF_TRANSPORT] == TRANSPORT_WOOW_TUNNEL
    assert data[CONF_INSTANCE_UID] == "ha_01-2"
    assert data["home_id"] == 3 and data["workspace_id"] == 2
    assert data["product_type"] == PRODUCT_SMART_HOME
    assert data["service_kind"] == "remote_access"
    assert data["token"] == {"access_token": "oauth"}
    assert "client_config" not in data and "tunnel_token" not in data
    flow.async_set_unique_id.assert_awaited_once_with("3")
    flow._abort_if_unique_id_configured.assert_called_once()
    assert flow._async_api_request.await_args_list == [call("GET", OPTIONS), call("GET", LIST)]


async def test_single_woow_explicit_choice_no_credentials(flow):
    flow._async_api_request.return_value = {"homes": [
        {**WOOW, "client_config": "private", "tunnel_token": "private"},
    ]}
    assert (await flow.async_step_select_home())["step_id"] == "select_home"
    entry = await flow.async_step_select_home({"home": "3"})
    assert entry["data"][CONF_TRANSPORT] == TRANSPORT_WOOW_TUNNEL
    assert "private" not in repr(entry["data"])
    flow._async_api_request.assert_awaited_once_with("GET", OPTIONS)


@pytest.mark.parametrize(("change", "reason"), [
    ({"binding_state": "claimed"}, "woow_bound"),
    ({"binding_state": "legacy"}, "woow_bound"),
    ({"binding_conflict": True}, "woow_bound"),
    ({"connector_count": 1}, "woow_bound"),
    ({"woow_revoke_pending": True}, "woow_bound"),
    ({"state": "pending"}, "woow_not_ready"),
    ({"state": "suspended"}, "woow_not_ready"),
    ({"subscription": {"trial_expired": True}}, "trial_expired"),
    ({"transport": "other"}, "unsupported_transport"),
    ({"transport": None}, "unsupported_transport"),
    ({"transport": ""}, "unsupported_transport"),
])
async def test_cannot_claim_or_fall_back(flow, change, reason):
    flow._homes = [{**WOOW, **change}]
    result = await flow.async_step_select_home({"home": "3"})
    assert result["reason"] == reason
    flow._async_api_request.assert_not_awaited()
    flow.hass.async_create_task.assert_not_called()


async def test_catalog_disagreement_does_not_start_trial(flow):
    flow._async_api_request.side_effect = [
        {"homes": [HOME], "service_kind": "remote_access"}, {"homes": []},
    ]
    assert (await flow.async_step_select_home())["reason"] == "cannot_connect"
    assert flow._async_api_request.await_args_list == [call("GET", OPTIONS), call("GET", LIST)]
    flow.hass.async_create_task.assert_not_called()


async def test_woow_discovered_during_onboarding_is_never_prepared(flow):
    flow._onboarding_home = WOOW
    await flow._async_onboard()
    flow._async_api_request.assert_not_awaited()


@pytest.mark.parametrize("transport", ["other", "woow_tunnel"])
async def test_non_legacy_detail_never_reaches_token_endpoint(flow, transport):
    flow._onboarding_home = {**WOOW, "transport": transport}
    flow._claim_confirmed = True
    result = await flow.async_step_onboarding_finish()
    if transport == "other":
        assert result["reason"] == "unsupported_transport"
    else:
        assert result["data"][CONF_TRANSPORT] == TRANSPORT_WOOW_TUNNEL
    flow._async_api_request.assert_not_awaited()


async def test_concurrent_woow_creation_requires_selection_before_pairing(flow):
    flow._async_api_request.side_effect = [
        {"created": False, "workspace": {"id": 2, "name": "Workspace"}, "homes": [HOME]},
        {"homes": [WOOW]},
    ]
    await flow._async_onboard()
    assert (await flow.async_step_onboarding_finish())["step_id"] == "select_home"
    result = await flow.async_step_select_home({"home": "3"})
    assert result["data"][CONF_TRANSPORT] == TRANSPORT_WOOW_TUNNEL
    assert flow._async_api_request.await_count == 2
    assert flow._async_api_request.await_args == call("GET", LIST)


async def test_catalog_absent_transport_still_uses_legacy_flow(flow, monkeypatch):
    flow._async_api_request.side_effect = [
        {"homes": [HOME]}, {"homes": [{"id": 3, "state": "active"}]},
    ]
    start = AsyncMock(return_value={"step_id": "onboarding"})
    monkeypatch.setattr(flow, "async_step_onboarding", start)
    assert (await flow.async_step_select_home())["step_id"] == "onboarding"
    start.assert_awaited_once()
    assert "transport" not in HOME


async def test_invalid_identity_aborts_without_claim(flow, monkeypatch):
    monkeypatch.setattr(cf, "async_instance_identity", AsyncMock(return_value=("bad/uid", "")))
    flow._homes = [WOOW]
    assert (await flow.async_step_select_home({"home": "3"}))["reason"] == "unknown"
    flow._async_api_request.assert_not_awaited()


async def test_oauth_to_home_preserves_identity_without_connector_secrets(flow):
    flow._async_api_request.side_effect = [
        {"workspaces": [{"id": 2, "name": "Workspace"}]},
        {"homes": [{**WOOW, "client_config": "private", "tunnel_token": "private"}]},
    ]
    result = await flow.async_oauth_create_entry({
        "auth_implementation": DOMAIN, "token": {"access_token": "oauth", "client_config": "private"},
        "tunnel_token": "private",
    })
    assert result["step_id"] == "select_home"
    assert "private" not in repr(flow._homes)
    entry = await flow.async_step_select_home({"home": "3"})
    assert "private" not in repr(entry["data"])
    assert entry["data"]["subdomain"] == "demo"
    assert entry["data"][CONF_INSTANCE_UID] == "ha_01-2"
    assert "woow_paired" not in entry["data"]
    assert all(args.args[0] == "GET" for args in flow._async_api_request.await_args_list)


async def test_reauth_only_updates_oauth_fields(flow, monkeypatch):
    flow.context = {"source": cf.SOURCE_REAUTH}
    entry = MagicMock(data={"instance_uid": "ha_01-2", "transport": "woow_tunnel", "woow_paired": True})
    monkeypatch.setattr(flow, "_get_reauth_entry", MagicMock(return_value=entry))
    reload_entry = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", reload_entry)
    await flow.async_oauth_create_entry({
        "auth_implementation": DOMAIN, "token": {"access_token": "new", "tunnel_token": "private"},
        "transport": "cloudflare", "instance_uid": "other", "client_config": "private",
    })
    reload_entry.assert_called_once_with(entry, data_updates={
        "auth_implementation": DOMAIN, "token": {"access_token": "new"},
    })
    flow._async_api_request.assert_not_awaited()


NEW_HOME = "/api/smarthome/homes/3"


def _first_order(state):
    """HA's order is answered before the platform has set the new home up."""
    return [
        {"created": True, "workspace": {"id": 2, "name": "Workspace"},
         "homes": [{**HOME, "state": state}]},
        {"homes": [WOOW]},  # the list is where the transport comes from
    ]


@pytest.mark.parametrize("state", ["pending", "provisioning"])
async def test_first_order_from_ha_pairs_without_adding_twice(flow, monkeypatch, state):
    monkeypatch.setattr(cf.asyncio, "sleep", AsyncMock())
    flow.hass.async_create_task = asyncio.create_task
    home = {**WOOW, "state": state, "workspace_id": 2, "setup_requested": True}
    flow._async_api_request.side_effect = [
        *_first_order(state),
        {"home": home},
        {"home": {**home, "state": "error"}},  # a retry is still queued
        {"home": {**home, "state": "active", "setup_requested": False}},
    ]
    assert (await flow.async_step_onboarding())["type"] == "progress"
    await flow._onboarding_task
    assert (await flow.async_step_onboarding())["type"] == "progress_done"
    # Pairing stays a deliberate choice of the home.
    assert (await flow.async_step_onboarding_finish())["step_id"] == "select_home"
    entry = await flow.async_step_select_home({"home": "3"})
    assert entry.get("reason") is None
    assert entry["data"][CONF_TRANSPORT] == TRANSPORT_WOOW_TUNNEL
    assert entry["data"]["subdomain"] == "demo"
    # Only reads while waiting: a Woow Tunnel home is never "prepared".
    assert [c.args for c in flow._async_api_request.await_args_list] == [
        ("POST", "/api/smarthome/onboarding"), ("GET", LIST),
        ("GET", NEW_HOME), ("GET", NEW_HOME), ("GET", NEW_HOME)]


@pytest.mark.parametrize("outcome", [
    {"state": "error", "setup_requested": False},
    {"state": "suspended"},
    {"state": "deleting"},
    {"workspace_id": 9},
    {"id": 4},
])
async def test_new_home_that_cannot_get_ready_is_never_offered(flow, monkeypatch, outcome):
    monkeypatch.setattr(cf.asyncio, "sleep", AsyncMock())
    flow.hass.async_create_task = asyncio.create_task
    flow._async_api_request.side_effect = [
        *_first_order("pending"), {"home": {**WOOW, "workspace_id": 2, **outcome}},
    ]
    assert (await flow.async_step_onboarding())["type"] == "progress"
    await asyncio.wait([flow._onboarding_task])
    assert (await flow.async_step_onboarding())["type"] == "progress_done"
    assert (await flow.async_step_onboarding_finish())["reason"] == "onboarding_failed"
    assert flow._async_api_request.await_count == 3


async def test_new_home_that_stays_pending_ends_the_setup(flow, monkeypatch):
    real_sleep, real_timeout = asyncio.sleep, asyncio.timeout
    monkeypatch.setattr(cf.asyncio, "sleep", lambda _seconds: real_sleep(0))
    monkeypatch.setattr(cf.asyncio, "timeout", lambda _seconds: real_timeout(0.05))
    flow.hass.async_create_task = asyncio.create_task
    answers = iter(_first_order("pending"))
    pending = {"home": {**WOOW, "state": "pending", "workspace_id": 2}}

    async def request(*_args, **_kwargs):
        await real_sleep(0)
        return next(answers, pending)

    flow._async_api_request.side_effect = request
    assert (await flow.async_step_onboarding())["type"] == "progress"
    await asyncio.wait([flow._onboarding_task])
    assert (await flow.async_step_onboarding())["type"] == "progress_done"
    assert (await flow.async_step_onboarding_finish())["reason"] == "onboarding_failed"


async def test_expired_trial_home_is_not_waited_for(flow):
    flow._onboarding_home = {**WOOW, "state": "pending", "subscription": {"trial_expired": True}}
    await flow._async_onboard()
    assert (await flow.async_step_onboarding_finish())["reason"] == "trial_expired"
    flow._async_api_request.assert_not_awaited()


async def test_new_member_without_a_workspace_pairs_on_the_first_try(flow, monkeypatch):
    """The whole first run inside HA: the order also creates the workspace."""
    monkeypatch.setattr(cf.asyncio, "sleep", AsyncMock())
    flow.hass.async_create_task = asyncio.create_task
    flow._selected_workspace_id = flow._selected_workspace_name = None
    home = {**WOOW, "state": "pending", "workspace_id": 2, "setup_requested": True}
    flow._async_api_request.side_effect = [
        {"workspaces": [], "has_memberships": False},
        *_first_order("pending"),
        {"home": home},
        {"home": {**home, "state": "active", "setup_requested": False,
                  "client_config": "private", "tunnel_token": "private"}},
    ]
    result = await flow.async_oauth_create_entry(
        {"auth_implementation": DOMAIN, "token": {"access_token": "oauth"}})
    assert result["type"] == "progress"
    await flow._onboarding_task
    assert (await flow.async_step_onboarding())["type"] == "progress_done"
    assert (await flow.async_step_onboarding_finish())["step_id"] == "select_home"
    assert "private" not in repr(flow._homes)
    entry = await flow.async_step_select_home({"home": "3"})
    assert entry.get("reason") is None
    assert entry["data"][CONF_TRANSPORT] == TRANSPORT_WOOW_TUNNEL
    assert entry["data"]["workspace_id"] == 2


@pytest.mark.parametrize("change", [
    {"state": "suspended"},
    {"state": "error"},
    {"state": "pending", "transport": "other"},
])
async def test_only_a_woow_home_still_being_set_up_is_waited_for(flow, change):
    flow._onboarding_home = {**WOOW, **change}
    await flow._async_onboard()
    flow._async_api_request.assert_not_awaited()


async def test_cloudflare_wait_ends_when_the_home_is_served_by_woow_tunnel(flow, monkeypatch):
    monkeypatch.setattr(cf.asyncio, "sleep", AsyncMock())
    flow._onboarding_home = {**HOME, "state": "pending"}
    flow._async_api_request.side_effect = [
        {"home": {**HOME, "state": "pending"}},  # prepare
        {"home": {**WOOW, "state": "pending", "workspace_id": 2}},
    ]
    await flow._async_onboard()
    assert flow._async_api_request.await_count == 2
    # Still a deliberate choice, never an automatic Woow pairing.
    assert (await flow.async_step_onboarding_finish())["step_id"] == "select_home"

"""Woow Smart Home lifecycle tests. Real integration with isolated service doubles."""
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from custom_components import woow_paas_smart_home as integration
from custom_components.woow_paas_smart_home.api_client import ApiError
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

pytestmark = pytest.mark.asyncio
HOST = "paas-sm-abcdef12-3456789a.wt-sm.woowtech.io"
SETTINGS = "TEST-CLIENT-SETTINGS"


@pytest.fixture
def home(monkeypatch):
    hass = MagicMock()
    hass.config.api = SimpleNamespace(port=8123, use_ssl=False)
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    hass.config_entries.async_entries.return_value = []
    hass.async_create_task.side_effect = lambda coro, name: asyncio.create_task(coro)
    hass.is_stopping = False
    entry = MagicMock()
    entry.entry_id = "sh-test"
    entry.data = {"instance_uid": "one", "home_id": 6, "transport": "woow_tunnel",
                  "subdomain": HOST.split(".")[0]}

    def update(target, *, data):
        target.data = data

    hass.config_entries.async_update_entry.side_effect = update
    entry.async_create_background_task.side_effect = (
        lambda hass, coro, name: asyncio.create_task(coro, name=name)
    )
    api = AsyncMock()
    api.get_home.return_value = {"transport": "woow_tunnel", "binding_state": "claimed"}
    api.get_woow_config.return_value = {"client_config": SETTINGS, "public_url": "https://" + HOST}
    manager = MagicMock()
    manager.ensure_binary = AsyncMock(return_value=True)
    manager.stop_tunnel = AsyncMock(return_value=True)
    manager.start_tunnel = AsyncMock(return_value=True)
    manager.cleanup_binary = AsyncMock()
    coord = MagicMock(instance_deleted=False, binding_released=False)
    coord.async_config_entry_first_refresh = AsyncMock()
    coord.async_cancel_access_reset = AsyncMock()
    coord_ctor = MagicMock(return_value=coord)
    cf = MagicMock(side_effect=AssertionError("Cloudflare fallback"))
    for key, item in (
        ("WoowPaasApiClient", MagicMock(return_value=api)),
        ("async_get_config_entry_implementation", AsyncMock()),
        ("async_instance_identity", AsyncMock(return_value=("one", "here"))),
        ("OAuth2Session", MagicMock()), ("CloudflaredManager", cf),
        ("FrpcManager", MagicMock(return_value=manager)),
        ("TunnelCoordinator", coord_ctor), ("async_manage_mcp", AsyncMock()),
        ("_async_revoke_platform_token", AsyncMock()),
    ):
        monkeypatch.setattr(integration, key, item)
    monkeypatch.setattr(integration.ir, "async_delete_issue", MagicMock())
    return SimpleNamespace(
        hass=hass, entry=entry, api=api, manager=manager, coord=coord, cf=cf, ctor=coord_ctor
    )


async def test_claim_boot_unload_resume_and_delete(home):
    h = home
    h.entry.data["tunnel_token"] = "unusable"
    assert await integration.async_setup_entry(h.hass, h.entry)
    await asyncio.wait_for(h.entry.runtime_data.start_task, 3)
    h.manager.start_tunnel.assert_awaited_once_with(SETTINGS)
    holder = h.api.get_woow_config.await_args.args[1]
    assert re.fullmatch(r"ha1_[0-9a-f]{60}", holder)
    h.api.get_woow_config.assert_awaited_once_with(6, holder, resume_only=False)
    assert h.ctor.call_args.kwargs["subdomain"] == HOST
    assert h.entry.data["woow_paired"]
    assert SETTINGS not in repr(h.entry.data)
    assert "tunnel_token" not in h.entry.data
    assert await integration.async_unload_entry(h.hass, h.entry)
    h.manager.stop_tunnel.assert_awaited_once()
    h.api.release_woow_config.assert_not_called()
    assert await integration.async_setup_entry(h.hass, h.entry)
    h.api.get_woow_config.assert_awaited_with(6, holder, resume_only=True)
    await integration.async_unload_entry(h.hass, h.entry)
    await integration.async_remove_entry(h.hass, h.entry)
    h.api.release_woow_config.assert_awaited_once_with(6, holder)
    h.manager.cleanup_binary.assert_awaited_once()
    h.cf.assert_not_called()


@pytest.mark.parametrize("status,exc", [(409, ConfigEntryError), (503, ConfigEntryNotReady)])
async def test_invalid_or_failed_resume_does_not_fallback(home, status, exc):
    home.entry.data.update(woow_paired=True, tunnel_token="unusable")
    home.api.get_woow_config.side_effect = ApiError(status, SETTINGS)
    with pytest.raises(exc) as error:
        await integration.async_setup_entry(home.hass, home.entry)
    assert SETTINGS not in str(error.value)
    home.api.get_woow_config.assert_awaited_once_with(6, "one", resume_only=True)
    home.cf.assert_not_called()
    home.manager.start_tunnel.assert_not_called()


@pytest.mark.parametrize("change", [
    {"binding_state": "unbound"}, {"woow_revoke_pending": True},
    {"transport": "cloudflare"}, {"state": "suspended"},
])
async def test_invalid_previous_binding_never_reclaims(home, change):
    home.entry.data["woow_paired"] = True
    home.api.get_home.return_value.update(change)
    with pytest.raises((ConfigEntryError, ConfigEntryNotReady)):
        await integration.async_setup_entry(home.hass, home.entry)
    home.api.get_woow_config.assert_not_called()
    home.cf.assert_not_called()


async def test_copy_never_releases_original(home):
    home.entry.data.update(instance_uid="different", woow_paired=True)
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_woow_config.assert_not_called()
    home.api.get_woow_config.assert_not_called()


@pytest.mark.parametrize("port,ssl", [(80, False), (8123, True)])
async def test_wrong_origin_does_not_publish(home, port, ssl):
    home.hass.config.api = SimpleNamespace(port=port, use_ssl=ssl)
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    home.api.get_woow_config.assert_not_called()
    home.cf.assert_not_called()


async def test_unload_cancels_pending_retry(home):
    assert await integration.async_setup_entry(home.hass, home.entry)
    await asyncio.sleep(0)
    assert await integration.async_unload_entry(home.hass, home.entry)
    assert home.entry.runtime_data.start_task.cancelled()
    home.manager.start_tunnel.assert_not_called()

@pytest.mark.parametrize("change", [
    {"binding_state": "unbound"}, {"woow_revoke_pending": True},
    {"transport": "cloudflare"}, {"bound_at": "2026-12-17T09:14:15"},
])
async def test_readback_ends_old_connector_and_removes_url(hass, change):
    from custom_components.woow_paas_smart_home.const import TunnelStatus
    from custom_components.woow_paas_smart_home.coordinator import TunnelCoordinator

    entry = MagicMock()
    entry.data = {"transport": "woow_tunnel"}
    entry.entry_id = "t"
    api = AsyncMock()
    manager = MagicMock(is_running=True)
    manager.stop_tunnel = AsyncMock(return_value=True)

    async def stop():
        manager.is_running = False
        return True

    manager.stop_tunnel.side_effect = stop
    coord = TunnelCoordinator(hass, api_client=api, tunnel_manager=manager,
                              config_entry=entry, instance_id=6, subdomain=HOST)
    active = {"transport": "woow_tunnel", "state": "active", "binding_state": "claimed",
              "tunnel_status": "connected", "bound_at": "2026-12-17T09:14:11"}
    api.get_home_status.side_effect = [active, ApiError(503, "offline"), {**active, **change}, active]
    status = await coord._async_update_data()
    assert status.is_connected and status.subdomain_url == "https://" + HOST
    unknown = await coord._async_update_data()
    assert unknown.status == TunnelStatus.UNKNOWN and not unknown.is_connected
    manager.stop_tunnel.assert_not_called()
    for _ in range(2):
        disconnected = await coord._async_update_data()
        assert coord.binding_released and not disconnected.is_connected
        assert disconnected.subdomain_url == ""
    manager.stop_tunnel.assert_awaited()


async def test_woow_retries_unconfirmed_stop_after_bound_at_disappears(hass):
    """An old connected reply cannot cancel an outstanding stop request."""
    from homeassistant.helpers.update_coordinator import UpdateFailed
    from custom_components.woow_paas_smart_home.const import TunnelStatus
    from custom_components.woow_paas_smart_home.coordinator import TunnelCoordinator

    entry = MagicMock(data={"transport": "woow_tunnel"}, entry_id="t")
    api = AsyncMock()
    manager = MagicMock(is_running=True)
    manager.stop_tunnel = AsyncMock(return_value=False)
    coord = TunnelCoordinator(hass, api_client=api, tunnel_manager=manager,
                              config_entry=entry, instance_id=6, subdomain=HOST)
    claimed = {"transport": "woow_tunnel", "state": "active", "binding_state": "claimed",
               "tunnel_status": "connected", "access_revision": 3}
    initial = {**claimed, "bound_at": "2026-12-17T09:14:11"}
    api.get_home_status.side_effect = [initial, {**initial, "access_revision": 4}, claimed, initial]

    # Cloudflare revision changes alone do not reset a Woow connector.
    for _ in range(2):
        coord.data = await coord._async_update_data()
        assert coord.data.is_connected
        assert coord.access_revision_attributes is None
    manager.stop_tunnel.assert_not_awaited()
    manager.reset_tunnel.assert_not_called()

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert coord.binding_released
    manager.stop_tunnel.assert_awaited_once()

    manager.is_running = False
    manager.stop_tunnel.return_value = True
    final = await coord._async_update_data()
    assert manager.stop_tunnel.await_count == 2
    assert final.status == TunnelStatus.DISCONNECTED
    assert not final.subdomain_url and coord.binding_released
    manager.start_tunnel.assert_not_called()


@pytest.mark.parametrize(("failure", "error"), [
    (ValueError("invalid reply"), ConfigEntryError),
    (ApiError(503, "lost reply"), ConfigEntryNotReady),
])
async def test_remove_after_uncertain_first_claim_on_restart(home, failure, error):
    """The server can already hold our claim when HA rejects or loses the reply."""
    home.api.get_woow_config.side_effect = failure
    with pytest.raises(error):
        await integration.async_setup_entry(home.hass, home.entry)
    holder = home.api.get_woow_config.await_args.args[1]
    assert re.fullmatch(r"ha1_[0-9a-f]{60}", holder)
    home.api.get_woow_config.assert_awaited_once_with(6, holder, resume_only=False)
    assert not home.entry.data.get("woow_paired")
    home.manager.start_tunnel.assert_not_called()
    # Reconstruct the entry without runtime state, as after a restart.
    restored = MagicMock(data=dict(home.entry.data), entry_id=home.entry.entry_id)
    await integration.async_remove_entry(home.hass, restored)
    home.api.release_woow_config.assert_awaited_once_with(6, holder)
    home.api.release_tunnel_binding.assert_not_called()
    home.cf.assert_not_called()


async def test_unattempted_entry_never_releases(home):
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_woow_config.assert_not_called()


async def test_uncertain_first_claim_does_not_release_from_copy(home, monkeypatch):
    home.api.get_woow_config.side_effect = ValueError("invalid reply")
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    monkeypatch.setattr(integration, "async_instance_identity", AsyncMock(return_value=("two", "copy")))
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_woow_config.assert_not_called()


async def test_uncertain_claim_restarts_as_resume_only(home):
    home.api.get_woow_config.side_effect = [
        ApiError(503, "lost reply"), home.api.get_woow_config.return_value,
    ]
    with pytest.raises(ConfigEntryNotReady):
        await integration.async_setup_entry(home.hass, home.entry)
    home.entry.data = dict(home.entry.data)
    assert await integration.async_setup_entry(home.hass, home.entry)
    await integration.async_unload_entry(home.hass, home.entry)
    holder = home.api.get_woow_config.await_args_list[0].args[1]
    home.api.get_woow_config.assert_awaited_with(6, holder, resume_only=True)
    assert home.entry.data["woow_paired"]
    home.cf.assert_not_called()


@pytest.mark.parametrize("change", ["origin", "home", "missing_uid", "missing_transport"])
async def test_uncertain_claim_cannot_follow_changed_target(home, monkeypatch, change):
    home.api.get_woow_config.side_effect = ValueError("invalid reply")
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    if change == "origin":
        monkeypatch.setattr(integration, "API_BASE_URL", "https://fixture.invalid")
    elif change == "home":
        home.entry.data["home_id"] = 7
    elif change == "missing_uid":
        home.entry.data.pop("instance_uid")
    else:
        home.entry.data.pop("transport")
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_woow_config.assert_not_called()
    home.api.release_tunnel_binding.assert_not_called()
    home.api.get_home.assert_not_called()
    home.cf.assert_not_called()


async def test_legacy_no_transport_keeps_legacy_release(home):
    # Keep a second entry so removal does not clean up a shared CF binary.
    home.hass.config_entries.async_entries.return_value = [MagicMock(entry_id="other")]
    home.entry.data.pop("transport")
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_tunnel_binding.assert_awaited_once_with(6, "one")
    home.api.release_woow_config.assert_not_called()


async def test_same_installation_new_entry_does_not_share_uncertain_holder(home):
    home.api.get_woow_config.side_effect = ValueError("lost")
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    original = home.api.get_woow_config.await_args.args[1]
    fresh = MagicMock(entry_id="new-entry", data={
        "instance_uid": "one", "home_id": 6, "transport": "woow_tunnel",
        "subdomain": HOST.split(".")[0],
    })
    home.api.get_woow_config.side_effect = None
    fresh.async_create_background_task = home.entry.async_create_background_task
    assert await integration.async_setup_entry(home.hass, fresh)
    await integration.async_unload_entry(home.hass, fresh)
    replacement = home.api.get_woow_config.await_args.args[1]
    assert original != replacement and "one" not in (original, replacement)
    assert fresh.data["instance_uid"] == home.entry.data["instance_uid"] == "one"
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_woow_config.assert_awaited_once_with(6, original)
    await integration.async_remove_entry(home.hass, fresh)
    home.api.release_woow_config.assert_awaited_with(6, replacement)


async def test_preexisting_woow_pair_keeps_installation_uid(home):
    home.entry.data["woow_paired"] = True
    assert await integration.async_setup_entry(home.hass, home.entry)
    home.api.get_woow_config.assert_awaited_once_with(6, "one", resume_only=True)
    await integration.async_unload_entry(home.hass, home.entry)
    await integration.async_remove_entry(home.hass, home.entry)
    home.api.release_woow_config.assert_awaited_once_with(6, "one")


async def test_pending_snapshot_moved_to_different_entry_cannot_claim_or_delete(home):
    home.api.get_woow_config.side_effect = ValueError("lost")
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, home.entry)
    moved = MagicMock(entry_id="other-entry", data=dict(home.entry.data))
    with pytest.raises(ConfigEntryError):
        await integration.async_setup_entry(home.hass, moved)
    await integration.async_remove_entry(home.hass, moved)
    home.api.get_home.assert_not_called()
    home.api.release_woow_config.assert_not_called()

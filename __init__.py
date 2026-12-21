"""The Woow PaaS Smart Home integration."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import (
    config_entry_oauth2_flow,
)
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    OAuth2Session,
    async_get_config_entry_implementation,
)
from homeassistant.helpers.typing import ConfigType

from .api_client import (
    AlreadyBoundError,
    ApiError,
    AuthenticationError,
    InsufficientRoleError,
    WoowPaasApiClient,
)
from .cloudflared_manager import CloudflaredManager
from .const import (
    API_BASE_URL,
    CONF_HOME_ID,
    CONF_HOME_NAME,
    CONF_INSTANCE_LABEL,
    CONF_INSTANCE_UID,
    CONF_PRODUCT_TYPE,
    CONF_SUBDOMAIN,
    CONF_TRANSPORT,
    CONF_TUNNEL_ID,
    CONF_TUNNEL_TOKEN,
    CONF_WORKSPACE_ID,
    DOMAIN,
    OAUTH2_CLIENT_ID,
    OAUTH2_REVOKE,
    PLATFORMS,
    PRODUCT_SECURITY_ACCESS,
    PRODUCT_SMART_HOME,
    SERVICE_GET_STATUS,
    SERVICE_START_TUNNEL,
    SERVICE_STOP_TUNNEL,
    TRANSPORT_CLOUDFLARE,
    TRANSPORT_WOOW_TUNNEL,
)
from .coordinator import TunnelCoordinator, instance_deleted_issue_id
from .frpc_manager import FrpcManager
from .instance_identity import async_instance_identity
from .mcp_setup import async_manage_mcp
from .oauth2 import create_implementation
from .oauth_callback_view import async_register_woow_callback_view

_LOGGER = logging.getLogger(__name__)

# 隧道 bring-up 的重試退避（秒）。起點 30 秒讓「剛開機、網路還沒好」的常見情況很快
# 就補上；上限 10 分鐘讓長時間斷線時不會洗版，又保證網路回來後十分鐘內一定接上。
_TUNNEL_RETRY_INITIAL = 30
_TUNNEL_RETRY_MAX = 600

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("home_id"): vol.Coerce(str),
        vol.Optional("product_type"): vol.In(
            [PRODUCT_SMART_HOME, PRODUCT_SECURITY_ACCESS]
        ),
    }
)

type WoowConfigEntry = ConfigEntry[WoowRuntimeData]


@dataclass(frozen=True)
class WoowRuntimeData:
    """Runtime data stored in entry.runtime_data for each config entry."""

    api_client: WoowPaasApiClient
    tunnel_manager: CloudflaredManager | FrpcManager
    coordinator: TunnelCoordinator
    session: OAuth2Session
    unsub_tunnel_status: Callable[[], None] | None = None
    start_task: asyncio.Task[None] | None = None


def _find_entry_and_data(
    hass: HomeAssistant, home_id: str, product_type: str | None = None
) -> tuple[WoowConfigEntry, WoowRuntimeData]:
    """Find the loaded config entry and runtime data for a given instance id.

    ``home_id`` is the instance id (smart home id or security access id); it is
    stored under CONF_HOME_ID for both products. A smart home and a security
    access can carry the same numeric id (independent backend id sequences), so
    ``product_type`` disambiguates. Without it, an ambiguous match raises rather
    than silently operating on the wrong product (fail loudly).

    Raises:
        HomeAssistantError: if no loaded entry matches, or the match is ambiguous.

    """
    matches: list[tuple[WoowConfigEntry, WoowRuntimeData]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if str(entry.data.get(CONF_HOME_ID)) != str(home_id):
            continue
        entry_product = entry.data.get(CONF_PRODUCT_TYPE, PRODUCT_SMART_HOME)
        if product_type is not None and entry_product != product_type:
            continue
        runtime_data = getattr(entry, "runtime_data", None)
        if runtime_data is not None:
            matches.append((entry, runtime_data))

    if not matches:
        suffix = f", product_type={product_type}" if product_type else ""
        raise HomeAssistantError(
            f"No loaded config entry found for home_id={home_id}{suffix}"
        )
    if len(matches) > 1:
        products = ", ".join(
            entry.data.get(CONF_PRODUCT_TYPE, PRODUCT_SMART_HOME)
            for entry, _ in matches
        )
        raise HomeAssistantError(
            f"Ambiguous home_id={home_id}: matches multiple products "
            f"({products}). Pass product_type to disambiguate."
        )
    return matches[0]


def _uses_woow(entry: WoowConfigEntry) -> bool:
    """Select the persisted transport. Only older entries omit it."""
    transport = entry.data.get(CONF_TRANSPORT, TRANSPORT_CLOUDFLARE)
    product = entry.data.get(CONF_PRODUCT_TYPE, PRODUCT_SMART_HOME)
    if ("woow_binding" in entry.data or "woow_claim_pending" in entry.data) and (
        transport != TRANSPORT_WOOW_TUNNEL
        or entry.data.get("woow_binding") != _woow_claim_target(entry)
    ):
        raise ConfigEntryError("Woow Tunnel claim target changed")
    if transport == TRANSPORT_CLOUDFLARE:
        return False
    if transport != TRANSPORT_WOOW_TUNNEL or product != PRODUCT_SMART_HOME:
        raise ConfigEntryError("Unsupported tunnel transport for this service")
    return True


def _woow_claim_target(entry: WoowConfigEntry) -> dict[str, object]:
    """Keep the original local destination and identity across HA restarts."""
    return {
        "entry_id": entry.entry_id,
        "origin": API_BASE_URL,
        "home_id": entry.data.get(CONF_HOME_ID),
        "instance_uid": entry.data.get(CONF_INSTANCE_UID),
    }


def _woow_holder(entry: WoowConfigEntry) -> str:
    """Use one stable public binding label per new entry, never a response value."""
    uid = entry.data.get(CONF_INSTANCE_UID)
    if not isinstance(uid, str) or not uid:
        raise ConfigEntryError("Missing installation identity")
    if "woow_binding" not in entry.data:
        # Previously paired entries predate entry-specific labels. Never try both.
        if entry.data.get("woow_paired") and "woow_claim_pending" not in entry.data:
            return uid
        raise ConfigEntryError("Missing Woow Tunnel binding identity")
    if not isinstance(entry.entry_id, str) or not entry.entry_id:
        raise ConfigEntryError("Missing config entry identity")
    label = f"woow-ha-v1\0{uid}\0{entry.entry_id}".encode()
    return "ha1_" + hashlib.sha256(label).hexdigest()[:60]


async def _woow_settings(
    entry: WoowConfigEntry, client: WoowPaasApiClient, *, resume: bool
) -> tuple[str, str]:
    """Get a fresh in-memory config. Never retry a resume as a claim."""
    uid = _woow_holder(entry)
    home_id = entry.data[CONF_HOME_ID]
    try:
        if resume:
            # Older platform builds ignored resume_only. Check their state too.
            home = await client.get_home(home_id)
            if (home.get("transport") != TRANSPORT_WOOW_TUNNEL
                    or home.get("binding_state") != "claimed"
                    or home.get("woow_revoke_pending")):
                raise ConfigEntryError("Woow Tunnel was released. Pair this home again.")
            if home.get("state") == "suspended":
                raise ConfigEntryNotReady("Woow Tunnel is suspended")
        info = await client.get_woow_config(home_id, uid, resume_only=resume)
        hostname = info["public_url"].removeprefix("https://")
        prefix = entry.data.get(CONF_SUBDOMAIN)
        if prefix and prefix not in (hostname, hostname.partition(".")[0]):
            raise ConfigEntryError("Woow Tunnel address changed. Check the selected home.")
        return info["client_config"], hostname
    except InsufficientRoleError:
        raise ConfigEntryError("Workspace owner or administrator required") from None
    except AuthenticationError:
        raise ConfigEntryAuthFailed("Woow Tunnel authorization failed") from None
    except ApiError as err:
        if err.status >= 500 or err.status in (408, 429):
            raise ConfigEntryNotReady("Woow Tunnel temporarily unavailable") from None
        raise ConfigEntryError("Woow Tunnel pairing refused. Check the binding in PaaS.") from None
    except (aiohttp.ClientError, TimeoutError):
        raise ConfigEntryNotReady("Cannot contact the Woow Tunnel service") from None
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ConfigEntryError("Invalid Woow Tunnel configuration") from None


async def _cancel_initial_start(runtime: WoowRuntimeData) -> None:
    """A stop requested during download must cancel the pending retry too."""
    task = runtime.start_task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Woow PaaS Smart Home component."""
    config_entry_oauth2_flow.async_register_implementation(
        hass, DOMAIN, create_implementation(hass)
    )
    async_register_woow_callback_view(hass)

    async def _handle_start_tunnel(call: ServiceCall) -> None:
        """Handle start_tunnel service call."""
        home_id = call.data["home_id"]
        entry, runtime_data = _find_entry_and_data(
            hass, home_id, call.data.get("product_type")
        )

        if runtime_data.coordinator.instance_deleted:
            raise HomeAssistantError(
                f"home_id={home_id} has been deleted on the Woow PaaS platform; "
                "remove this integration entry"
            )

        manager = runtime_data.tunnel_manager
        if _uses_woow(entry):
            if runtime_data.coordinator.binding_released:
                raise HomeAssistantError("Woow Tunnel was released. Pair this home again.")
            current_uid, _ = await async_instance_identity(hass)
            if current_uid != entry.data.get(CONF_INSTANCE_UID):
                raise HomeAssistantError("Woow Tunnel installation changed")
            await _cancel_initial_start(runtime_data)
            tunnel_token, _ = await _woow_settings(entry, runtime_data.api_client, resume=True)
        else:
            tunnel_token = entry.data.get(CONF_TUNNEL_TOKEN)
            if not tunnel_token:
                raise HomeAssistantError(f"No tunnel token for home_id={home_id}")
        if not await manager.ensure_binary():
            raise HomeAssistantError("Tunnel connector unavailable")

        if _uses_woow(entry) and (
            runtime_data.coordinator.binding_released or runtime_data.coordinator.instance_deleted
        ):
            raise HomeAssistantError("Woow Tunnel is no longer bound")
        started = await manager.start_tunnel(tunnel_token)
        runtime_data.coordinator.async_update_local_status()
        if not started:
            raise HomeAssistantError("Failed to start tunnel")

    async def _handle_stop_tunnel(call: ServiceCall) -> None:
        """Handle stop_tunnel service call."""
        home_id = call.data["home_id"]
        _, runtime_data = _find_entry_and_data(
            hass, home_id, call.data.get("product_type")
        )

        await _cancel_initial_start(runtime_data)
        stopped = await runtime_data.tunnel_manager.stop_tunnel()
        runtime_data.coordinator.async_update_local_status()
        if not stopped:
            raise HomeAssistantError("Failed to stop tunnel")

    async def _handle_get_status(call: ServiceCall) -> ServiceResponse:
        """Handle get_status service call."""
        home_id = call.data["home_id"]
        entry, runtime_data = _find_entry_and_data(
            hass, home_id, call.data.get("product_type")
        )

        # 行程可能在兩輪輪詢之間起停（service 或自己掛掉）；先用即時的
        # tunnel_running 重跑合併表，回傳的三個欄位才彼此一致。
        runtime_data.coordinator.async_update_local_status()
        coord_data = runtime_data.coordinator.data
        return {
            "product_type": entry.data.get(CONF_PRODUCT_TYPE, PRODUCT_SMART_HOME),
            "tunnel_running": runtime_data.tunnel_manager.is_running,
            "tunnel_status": coord_data.status if coord_data else "unknown",
            "tunnel_connected": coord_data.is_connected if coord_data else False,
            "home_id": str(entry.data.get(CONF_HOME_ID, "")),
            "home_name": entry.data.get(CONF_HOME_NAME, ""),
            "workspace_id": str(entry.data.get(CONF_WORKSPACE_ID, "")),
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_START_TUNNEL,
        _handle_start_tunnel,
        schema=SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_TUNNEL,
        _handle_stop_tunnel,
        schema=SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_STATUS,
        _handle_get_status,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    return True


async def _async_start_tunnel_with_retry(
    entry: WoowConfigEntry,
    tunnel_manager: CloudflaredManager | FrpcManager,
    product_type: str,
    instance_id: int | str,
    is_deleted: Callable[[], bool] = lambda: False,
    *,
    woow_config: str | None = None,
) -> None:
    """把隧道拉起來，失敗就退避重試，直到成功（或工作被取消）。

    **必須重試，不能失敗一次就放棄。** 這條路徑上每一步都可能因為「網路現在不好」
    而失敗，而那是會自己好的：實機遇過住家線路只有 4 KB/s，39MB 的 cloudflared
    下載中途 60 秒收不到資料而中斷。舊版在這裡記一行 error 就 ``return``，結果是
    整合永久半殘——sensor 照常輪詢（所以看起來「有在動」），但隧道永遠不會起來，
    而且**連重開 HA 都不會自癒**（重啟後同樣跑這一次、同樣失敗），使用者只能自己
    去 reload 整合，卻沒有任何線索告訴他該這麼做。

    退避從 30 秒倍增到 10 分鐘為止。不設重試上限：網路可能幾小時後才恢復，而放棄
    的代價（永久壞掉且無提示）遠大於每 10 分鐘試一次的成本。

    抽成模組層函式（而非留在 ``async_setup_entry`` 的閉包裡）是為了可測試：
    一個帶無限迴圈的閉包沒辦法在不架整個 config entry 的情況下驗證。

    ``is_deleted`` 為 True（status API 回 404，SA／SH 已在平台刪除）就停手：
    重試只會把 cloudflared 拉起來連一條已不存在的 tunnel。
    """
    delay = _TUNNEL_RETRY_INITIAL
    attempt = 0
    await asyncio.sleep(1)  # let HA finish startup

    while True:
        attempt += 1
        if is_deleted():
            _LOGGER.info(
                "%s %s was deleted on the platform; not starting its tunnel",
                product_type,
                instance_id,
            )
            return
        try:
            tunnel_token = (
                woow_config if _uses_woow(entry) else entry.data.get(CONF_TUNNEL_TOKEN)
            )
            if not tunnel_token:
                _LOGGER.error(
                    "No tunnel token stored for %s %s; the tunnel cannot start. "
                    "Remove and re-add the integration to fetch one.",
                    product_type,
                    instance_id,
                )
                return

            if (await tunnel_manager.ensure_binary()
                    and (woow_config is None or not is_deleted())
                    and await tunnel_manager.start_tunnel(tunnel_token)):
                if attempt > 1:
                    _LOGGER.info(
                        "Tunnel for %s %s started on attempt %s",
                        product_type,
                        instance_id,
                        attempt,
                    )
                return
            reason = "Connector unavailable or tunnel failed to start"
        except asyncio.CancelledError:
            # HA 關機或卸載 config entry 會取消這個工作——那是正常結束，不是失敗，
            # 不可以吞掉後繼續重試（會攔住 HA 關機）。
            raise
        except Exception as err:  # noqa: BLE001
            reason = type(err).__name__

        _LOGGER.warning(
            "Tunnel bring-up for %s %s failed (attempt %s): %s. "
            "Retrying in %s seconds.",
            product_type,
            instance_id,
            attempt,
            reason,
            delay,
        )
        await asyncio.sleep(delay)
        delay = min(delay * 2, _TUNNEL_RETRY_MAX)


async def async_setup_entry(hass: HomeAssistant, entry: WoowConfigEntry) -> bool:
    """Set up Woow PaaS Smart Home from a config entry."""
    implementation = await async_get_config_entry_implementation(hass, entry)
    session = OAuth2Session(hass, entry, implementation)

    api_client = WoowPaasApiClient(session, API_BASE_URL)
    is_woow = _uses_woow(entry)

    product_type: str = entry.data.get(CONF_PRODUCT_TYPE, PRODUCT_SMART_HOME)
    instance_id: int = entry.data[CONF_HOME_ID]

    # #31 第一道（純本機，不靠平台）：這個 entry 是哪一台 HA 建的？
    #
    # 設定被搬到另一台機器的典型路徑是還原備份或複製整個映像——entry 連 tunnel
    # 權杖一起過去，開機就會有第二個 cloudflared 接上同一條 tunnel，而兩邊的 UI
    # 都顯示「已連線」。這裡在起隧道之前就擋下來，請人改綁自己的家。
    #
    # 0.4.11 以前建立的 entry 沒有這個欄位：第一次啟動時蓋章成本機 uid（那是唯一
    # 已知在跑的機器），之後才有判準。蓋章用 uid 不用 label——label 會隨使用者改
    # 名字漂動。
    this_uid, this_label = await async_instance_identity(hass)
    bound_uid = entry.data.get(CONF_INSTANCE_UID)
    if is_woow and not bound_uid:
        raise ConfigEntryError("Woow Tunnel requires the original installation identity")
    if not bound_uid:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_INSTANCE_UID: this_uid,
                  CONF_INSTANCE_LABEL: this_label},
        )
        _LOGGER.debug("Stamped this installation onto entry %s", entry.entry_id)
    elif bound_uid != this_uid:
        raise ConfigEntryError(
            f"This configuration belongs to another Home Assistant installation "
            f"({entry.data.get(CONF_INSTANCE_LABEL) or bound_uid}). Two "
            f"installations must not share one tunnel. The proxy could send "
            f"requests to whichever answers first, so the public address would "
            f"reach the wrong machine about half the time. Remove this entry and "
            f"add the Smart Home that belongs to this machine."
        )

    woow_config = None
    subdomain = entry.data.get(CONF_SUBDOMAIN, "")
    if is_woow:
        if hass.config.api is None or hass.config.api.port != 8123 or hass.config.api.use_ssl:
            raise ConfigEntryError("Woow Tunnel requires local Home Assistant HTTP on port 8123")
        tunnel_manager = FrpcManager(hass, entry.entry_id)
        # A POST may commit even if its response is lost or rejected. Remember
        # the attempt before awaiting it, without treating it as a valid pairing.
        resume = bool(entry.data.get("woow_paired")) or "woow_claim_pending" in entry.data
        if not resume:
            pending = {k: v for k, v in entry.data.items()
                       if k not in (CONF_TUNNEL_TOKEN, CONF_TUNNEL_ID, "client_config")}
            pending["woow_binding"] = _woow_claim_target(entry)
            pending["woow_claim_pending"] = True
            hass.config_entries.async_update_entry(entry, data=pending)
        woow_config, subdomain = await _woow_settings(entry, api_client, resume=resume)
        # No connector secrets in HA storage, logs, sensors or service responses.
        new_data = {k: v for k, v in entry.data.items()
                    if k not in (CONF_TUNNEL_TOKEN, CONF_TUNNEL_ID, "client_config")}
        new_data.pop("woow_claim_pending", None)
        new_data["woow_paired"] = True
        if new_data != entry.data:
            hass.config_entries.async_update_entry(entry, data=new_data)
    else:
        tunnel_manager = CloudflaredManager(hass)
        await _refresh_cloudflare(hass, entry, api_client, product_type, instance_id, this_uid, this_label)
        subdomain = entry.data.get(CONF_SUBDOMAIN, "")

    coordinator = TunnelCoordinator(
        hass,
        api_client=api_client,
        tunnel_manager=tunnel_manager,
        instance_id=instance_id,
        subdomain=subdomain,
        config_entry=entry,
        product_type=product_type,
    )
    await coordinator.async_config_entry_first_refresh()

    # Start tunnel in background (non-blocking)
    start_task = entry.async_create_background_task(
        hass,
        _async_start_tunnel_with_retry(
            entry,
            tunnel_manager,
            product_type,
            instance_id,
            lambda: coordinator.instance_deleted or (is_woow and coordinator.binding_released),
            woow_config=woow_config,
        ),
        f"woow_tunnel_start_{entry.entry_id}",
    )

    entry.runtime_data = WoowRuntimeData(
        api_client=api_client,
        start_task=start_task if is_woow else None,
        tunnel_manager=tunnel_manager,
        coordinator=coordinator,
        session=session,
        unsub_tunnel_status=tunnel_manager.async_add_state_listener(
            coordinator.async_update_local_status
        ),
    )

    # Forward entry setup to sensor platform
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if product_type == PRODUCT_SMART_HOME:
        entry.async_create_background_task(
            hass, async_manage_mcp(hass, entry, coordinator),
            f"woow_mcp_setup_{entry.entry_id}",
        )

    return True


async def _refresh_cloudflare(
    hass: HomeAssistant, entry: WoowConfigEntry, api_client: WoowPaasApiClient,
    product_type: str, instance_id: int, this_uid: str, this_label: str,
) -> None:
    """Refresh only existing Cloudflare Smart Home and Security Access entries."""
    is_sa = product_type == PRODUCT_SECURITY_ACCESS
    # Re-fetch tunnel token on startup to ensure freshness
    try:
        if is_sa:
            token_data = await api_client.get_access_tunnel_token(
                instance_id, this_uid, this_label)
            new_data = {
                **entry.data,
                CONF_TUNNEL_TOKEN: token_data["tunnel_token"],
                CONF_TUNNEL_ID: token_data["tunnel_id"],
            }
        else:
            token_data = await api_client.get_tunnel_token(
                instance_id, this_uid, this_label)
            new_data = {
                **entry.data,
                CONF_TUNNEL_TOKEN: token_data["tunnel_token"],
                CONF_TUNNEL_ID: token_data["tunnel_id"],
                CONF_SUBDOMAIN: token_data["subdomain"],
            }
        hass.config_entries.async_update_entry(entry, data=new_data)
        _LOGGER.debug("Refreshed tunnel token for %s %s", product_type, instance_id)
    except AlreadyBoundError as err:
        # #31 第二道（平台端判定）：平台說這個家綁在別台機器上。
        #
        # ⛔ 這裡刻意**不**退回用快取的權杖——其他 ApiError 可以，因為那些是
        # 「平台暫時答不出來」；這一個是平台明確回答「你不是綁定的那台」。拿舊
        # 權杖起隧道正是要防的那件事（第二個 cloudflared）。
        raise ConfigEntryError(
            f"The platform has this {'security access' if is_sa else 'smart home'} "
            f"bound to another Home Assistant installation"
            + (f" ({err.bound_to})" if err.bound_to else "")
            + (f" since {err.bound_at}" if err.bound_at else "")
            + ". Release the binding in the WOOW PaaS portal, or pick the one that "
            "belongs to this machine."
        ) from err
    except InsufficientRoleError:
        # 設定這個 entry 的人之後不再是 owner／admin（例如被降級）。平台不再交
        # 新 token，但重新授權修不好角色——觸發 reauth 只會讓 HA 卡在一個完成不了
        # 的流程、隧道也起不來。沿用已存的 token（平台端本來就無法撤回已交出的
        # token），並記下原因。
        _LOGGER.warning(
            "Not an owner/admin of the workspace for %s %s anymore; the platform "
            "no longer hands out its tunnel token. Using the cached token",
            product_type,
            instance_id,
        )
    except AuthenticationError as err:
        raise ConfigEntryAuthFailed(
            "Authentication failed during tunnel token refresh"
        ) from err
    except (ApiError, aiohttp.ClientError, TimeoutError) as err:
        if isinstance(err, ApiError) and err.status == HTTPStatus.CONFLICT:
            raise ConfigEntryError("Tunnel binding or transport changed") from None
        _LOGGER.warning(
            "Failed to refresh tunnel token on startup due to transient error, "
            "using cached token",
            exc_info=True,
        )


async def async_unload_entry(
    hass: HomeAssistant, entry: WoowConfigEntry
) -> bool:
    """Unload a Woow PaaS Smart Home config entry."""
    async def unload() -> bool:
        if getattr(entry.runtime_data, "start_task", None) is not None:
            await _cancel_initial_start(entry.runtime_data)
        # Finish a pending access reset before stopping its connector.
        await entry.runtime_data.coordinator.async_cancel_access_reset()
        if not await entry.runtime_data.tunnel_manager.stop_tunnel():
            return False
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if unloaded and entry.runtime_data.unsub_tunnel_status is not None:
            entry.runtime_data.unsub_tunnel_status()
        return unloaded

    # A reload requested through this tunnel disconnects its own HTTP caller.
    # Do not let that cancellation leave HA in UNLOAD_IN_PROGRESS with recovery
    # disabled. Finish the owned cleanup, then let HA complete its reload.
    task = hass.async_create_task(unload(), f"woow_unload_{entry.entry_id}")
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        if hass.is_stopping:
            raise asyncio.CancelledError
        _LOGGER.warning("Unload request cancelled; completed cleanup so HA can finish reloading")
    return result


async def async_remove_entry(
    hass: HomeAssistant, entry: WoowConfigEntry
) -> None:
    """Clean up resources when a config entry is removed."""
    ir.async_delete_issue(hass, DOMAIN, instance_deleted_issue_id(entry.entry_id))
    # ⚠ 順序：先放掉平台上的綁定，再撤銷 OAuth 權杖——反過來的話，放綁定那一槍會
    # 帶著已經失效的權杖出去，平台回 401，使用者就得自己去後台按「解除綁定」（#31）。
    await _async_release_platform_binding(hass, entry)
    await _async_revoke_platform_token(hass, entry)

    # Only clean up binary if no other entries remain for this domain
    remaining = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id
    ]
    if (entry.data.get(CONF_TRANSPORT) == TRANSPORT_WOOW_TUNNEL
            or "woow_claim_pending" in entry.data or "woow_binding" in entry.data):
        await FrpcManager(hass, entry.entry_id).cleanup_binary()
    elif not remaining:
        tunnel_manager = CloudflaredManager(hass)
        await tunnel_manager.cleanup_binary()


async def _async_release_platform_binding(
    hass: HomeAssistant, entry: WoowConfigEntry
) -> None:
    """使用者移除整合 ⇒ 告訴平台「這個家我不要了」，讓下一台 HA 能接（#31）。

    平台側一個家只發一份 tunnel 權杖（#1766），綁定記著是哪一台拿走的。沒有這一槍
    的話，換機器／重灌／RMA 都會卡住：新機器選那個家只會拿到 409，而使用者看不出
    要去後台按「解除綁定」。

    **一律 best-effort**：平台連不上、權杖已過期、網路不通……都不可以讓「移除整合」
    失敗——使用者按了刪除就是要刪掉，本機該清的東西已經清完了。失敗時留一行
    warning 指出補救方式（後台解綁），這是使用者唯一看得到的線索。

    帶的是 entry 裡**存下來的** uid（建立它的那台機器），不是現在這台的 uid：設定被
    還原到別台機器時兩者不同，而平台只認原本的持有者。
    """
    instance_uid = entry.data.get(CONF_INSTANCE_UID, "")
    if not instance_uid:
        # 0.4.11 以前建立、而且從來沒有被重新啟動過蓋章的 entry。平台那邊會是
        # legacy 綁定，照樣放得掉（平台對 legacy 不比對 uid）。
        _LOGGER.debug("Entry has no stored instance uid; releasing as legacy")

    product_type = entry.data.get(CONF_PRODUCT_TYPE, PRODUCT_SMART_HOME)
    instance_id = entry.data.get(CONF_HOME_ID)
    if instance_id is None:
        return
    try:
        implementation = await async_get_config_entry_implementation(hass, entry)
        client = WoowPaasApiClient(OAuth2Session(hass, entry, implementation),
                                   API_BASE_URL)
        if _uses_woow(entry):
            # DELETE also verifies the current holder under the platform lock.
            if not instance_uid or not (
                entry.data.get("woow_paired") or "woow_claim_pending" in entry.data
            ):
                return
            current_uid, _ = await async_instance_identity(hass)
            if current_uid != instance_uid:
                return
            await client.release_woow_config(instance_id, _woow_holder(entry))
        elif product_type == PRODUCT_SECURITY_ACCESS:
            await client.release_access_tunnel_binding(instance_id, instance_uid)
        else:
            await client.release_tunnel_binding(instance_id, instance_uid)
    except Exception:  # noqa: BLE001 - 移除整合不能因為平台連不上而失敗
        _LOGGER.warning(
            "Could not tell the platform that this installation no longer holds "
            "%s %s. The binding stays on the platform, so another Home Assistant "
            "cannot connect to it until somebody releases it in the WOOW PaaS "
            "portal (the smart home's \"Release binding\" action)",
            product_type, instance_id,
        )


async def _async_revoke_platform_token(
    hass: HomeAssistant, entry: WoowConfigEntry
) -> None:
    """移除 entry 時向平台撤銷它的 OAuth 授權（RFC 7009 ``/oauth2/revoke``）。

    不撤銷的話，移除後 refresh token 在平台上仍有效 30 天。平台的 token 紀錄
    一筆同時帶 access／refresh token，撤銷 refresh token 會把整筆標成 revoked，
    access token 跟著失效，所以送一個就夠。每個 entry 有自己的一組 token，
    同一個 HA 的其他 entry 不受影響。

    best-effort：任何失敗只記 log，絕不阻擋移除——使用者要移除的就是這個
    entry，平台連不上不該讓它卡住。
    """
    token = entry.data.get("token") or {}
    token_str = token.get("refresh_token") or token.get("access_token")
    if not token_str:
        return
    try:
        async with async_get_clientsession(hass).post(
            f"{API_BASE_URL}{OAUTH2_REVOKE}",
            data={"token": token_str, "client_id": OAUTH2_CLIENT_ID},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != HTTPStatus.OK:
                _LOGGER.warning(
                    "Revoking the platform OAuth token for %s returned HTTP %s",
                    entry.title,
                    resp.status,
                )
                return
        _LOGGER.debug("Revoked the platform OAuth token for %s", entry.title)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning(
            "Could not revoke the platform OAuth token for %s: %s",
            entry.title,
            str(err) or type(err).__name__,
        )

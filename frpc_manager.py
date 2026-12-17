"""Verified Linux frpc for one Smart Home config entry."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import platform
import sys
import tarfile
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple, TypeVar
from urllib.parse import urlsplit

import aiohttp
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .woow_config import validate_config

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

# GitHub release asset digests, for the entire gzip archive before parsing.
# https://github.com/fatedier/frp/releases/expanded_assets/v0.72.0
_VERSION = "0.72.0"
_SHA256 = {
    "amd64": "daf719b32ca2778770bb92955e231a07414d754378b9af328aa2642862479804",
    "arm64": "02180b857480302fd934e9ddbd50fe2f73229f99062f88756abc6de9df5e95cf",
}
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
_MAX_ARCHIVE = 20 * 1024 * 1024
_MAX_BINARY = 32 * 1024 * 1024
_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)
_RESTART_RETRY_INITIAL = 30
_RESTART_RETRY_MAX = 600
_START_DELAY = 1

# Avoid preexec_fn in threaded HA. Cover abrupt parent exit as well as HA stop.
# This isolated interpreter receives only the parent PID and /proc fd paths.
_LAUNCH = """
import ctypes, os, resource, signal, sys
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != int(sys.argv[1]):
    sys.exit(1)
os.execv(sys.argv[2], ['frpc', *sys.argv[3:]])
"""


class TunnelResetResult(NamedTuple):
    """Local process receipt only."""

    cutoff_verified: bool
    restarted: bool


def _memfd(name: str) -> BinaryIO:
    return os.fdopen(
        os.memfd_create(name, os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC), "w+b"
    )


def _seal(handle: BinaryIO) -> str:
    import fcntl

    handle.seek(0)
    # Some HA Python distributions omit the symbolic constants despite
    # kernel support. Linux UAPI values on our two supported architectures.
    add_seals = getattr(fcntl, "F_ADD_SEALS", 1033)
    get_seals = getattr(fcntl, "F_GET_SEALS", 1034)
    mask = (getattr(fcntl, "F_SEAL_WRITE", 8) | getattr(fcntl, "F_SEAL_GROW", 4)
            | getattr(fcntl, "F_SEAL_SHRINK", 2) | getattr(fcntl, "F_SEAL_SEAL", 1))
    fcntl.fcntl(handle, add_seals, mask)
    if fcntl.fcntl(handle, get_seals) & mask != mask:
        raise OSError("Incomplete Linux file seals")
    return f"/proc/self/fd/{handle.fileno()}"


def _store_archive(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(data)
            temp.flush()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


class FrpcManager:
    """Keep only the pinned release archive on disk, isolated by entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self._arch = _ARCH.get(platform.machine().lower(), "")
        self._asset = f"frp_{_VERSION}_linux_{self._arch}"
        key = hashlib.sha256(entry_id.encode()).hexdigest()
        self._archive_path = Path(hass.config.path(".woow_frpc")) / f"{key}.tar.gz"
        self._cache_lock = asyncio.Lock()
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._shutdown_unsubscribe: Callable[[], None] | None = None
        self._listener: Callable[[], None] | None = None
        self._desired_config: str | None = None

    def _supported(self) -> bool:
        return (
            platform.system() == "Linux"
            and self._arch in _SHA256
            and hasattr(os, "memfd_create")
        )

    def _read_archive(self) -> bytes | None:
        try:
            with self._archive_path.open("rb") as src:
                data = src.read(_MAX_ARCHIVE + 1)
        except FileNotFoundError:
            return None
        if len(data) <= _MAX_ARCHIVE and (
            hashlib.sha256(data).hexdigest() == _SHA256[self._arch]
        ):
            return data
        return None

    async def _download(self) -> bytes:
        url = f"https://github.com/fatedier/frp/releases/download/v{_VERSION}/{self._asset}.tar.gz"
        session = async_get_clientsession(self.hass)
        for hop in range(2):
            async with session.get(
                url, allow_redirects=False, timeout=_DOWNLOAD_TIMEOUT, auto_decompress=False
            ) as response:
                if not hop and response.status in (301, 302, 303, 307, 308):
                    url = response.headers.get("Location", "")
                    target = urlsplit(url)
                    if (
                        target.scheme != "https"
                        or target.netloc != "release-assets.githubusercontent.com"
                    ):
                        raise ValueError
                    continue
                if response.status != 200:
                    raise ValueError
                buf = io.BytesIO()
                async for chunk in response.content.iter_chunked(256 * 1024):
                    if buf.tell() + len(chunk) > _MAX_ARCHIVE:
                        raise ValueError
                    buf.write(chunk)
                data = buf.getvalue()
                if hashlib.sha256(data).hexdigest() != _SHA256[self._arch]:
                    raise ValueError
                return data
        raise ValueError

    async def ensure_binary(self) -> bool:
        """Require an official digest on both fresh downloads and cached releases."""
        if not self._supported() or self.hass.is_stopping:
            return False
        async with self._cache_lock:
            try:
                if await self.hass.async_add_executor_job(self._read_archive) is None:
                    data = await self._download()
                    await _finish(self.hass.async_add_executor_job(
                        _store_archive, self._archive_path, data
                    ))
            except (aiohttp.ClientError, OSError, ValueError):
                _LOGGER.warning("Unable to obtain a verified frpc release")
                return False
            return True

    async def cleanup_binary(self) -> None:
        """Leave other entries and legacy files alone."""
        async with self._cache_lock:
            await self.hass.async_add_executor_job(self._archive_path.unlink, True)

    def _open_image(self) -> BinaryIO:
        # Authenticate the exact snapshot read on every spawn, including retries.
        data = self._read_archive()
        if data is None:
            raise ValueError
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            member = archive.getmember(f"{self._asset}/frpc")
            if not member.isfile() or not 0 < member.size <= _MAX_BINARY:
                raise ValueError
            source = archive.extractfile(member)
            if source is None:
                raise ValueError
            with source:
                image = _memfd("frpc")
                try:
                    while chunk := source.read(256 * 1024):
                        image.write(chunk)
                    if image.tell() != member.size:
                        raise ValueError
                    os.fchmod(image.fileno(), 0o700)
                    _seal(image)
                    return image
                except BaseException:
                    image.close()
                    raise

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def has_cutoff_target(self) -> bool:
        return self._desired_config is not None or self._process is not None

    def async_add_state_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listener = listener

        def unsubscribe() -> None:
            if self._listener is listener:
                self._listener = None

        return unsubscribe

    def _notify(self) -> None:
        if self._listener is not None:
            try:
                self._listener()
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Unable to update local frpc status")

    async def _spawn(self, config: str) -> None:
        with await self.hass.async_add_executor_job(self._open_image) as image, _memfd("config") as fd:
            os.fchmod(fd.fileno(), 0o400)
            fd.write(config.encode())
            path = _seal(fd)
            if self.hass.is_stopping:
                return
            self._process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-S", "-B", "-c", _LAUNCH, str(os.getpid()),
                f"/proc/self/fd/{image.fileno()}", "-c", path,
                pass_fds=(image.fileno(), fd.fileno()), env={},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )

    async def _start_locked(self, config: str) -> bool:
        try:
            validate_config(config)
            if not self._supported() or self.hass.is_stopping:
                return False
            # Keep ownership even if unload cancels us during OS process creation.
            await _finish(self._spawn(config))
            await asyncio.sleep(_START_DELAY)
        except (KeyError, OSError, ValueError, tarfile.TarError):
            _LOGGER.warning("Unable to start verified frpc")
            return False
        if self.hass.is_stopping or not self.is_running:
            return False
        self._notify()
        return True

    async def _stop_locked(self) -> bool:
        self._desired_config = None
        watchdog, self._watchdog_task = self._watchdog_task, None
        if watchdog is not None and watchdog is not asyncio.current_task():
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        child = self._process
        if child is not None:
            for request, timeout in ((child.terminate, 5), (child.kill, 3)):
                if child.returncode is not None:
                    break
                try:
                    request()
                except ProcessLookupError:
                    pass
                except OSError:
                    _LOGGER.error("Unable to signal frpc")
                    return False
                with suppress(TimeoutError):
                    await asyncio.wait_for(child.wait(), timeout)
            if child.returncode is None:
                _LOGGER.error("Could not confirm frpc exit")
                return False
            self._process = None
            self._notify()
        if self._shutdown_unsubscribe:
            self._shutdown_unsubscribe()
            self._shutdown_unsubscribe = None
        return True

    async def _replace_locked(self, config: str | None) -> TunnelResetResult:
        if not await _finish(self._stop_locked()):
            return TunnelResetResult(False, False)
        if not config or self.hass.is_stopping:
            return TunnelResetResult(True, False)
        self._shutdown_unsubscribe = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_stop_on_shutdown
        )
        try:
            if await self._start_locked(config):
                self._desired_config = config
                self._watchdog_task = asyncio.create_task(self._watch(), name="woow_frpc_watchdog")
                return TunnelResetResult(True, True)
        finally:
            if self._desired_config is None:
                await _finish(self._stop_locked())
        return TunnelResetResult(True, False)

    async def start_tunnel(self, client_config: str) -> bool:
        """Report local child liveness. Platform status determines connectivity."""
        async with self._lock:
            if self._process is not None and self._desired_config is None:
                # An earlier stop was never confirmed. Only a verified stop can clear it.
                return False
            if (
                self.is_running and self._desired_config == client_config
                and not self.hass.is_stopping
            ):
                return True
            return (await self._replace_locked(client_config)).restarted

    async def reset_tunnel(self) -> TunnelResetResult:
        async with self._lock:
            return await self._replace_locked(self._desired_config)

    async def stop_tunnel(self) -> bool:
        async with self._lock:
            return await _finish(self._stop_locked())

    async def _async_stop_on_shutdown(self, _event: Any) -> None:
        self._shutdown_unsubscribe = None
        await self.stop_tunnel()

    async def _watch(self) -> None:
        delay = _RESTART_RETRY_INITIAL
        while self._desired_config is not None and not self.hass.is_stopping:
            if self._process is not None:
                await self._process.wait()
                self._notify()
            await asyncio.sleep(delay)
            async with self._lock:
                if self._desired_config is None or self.hass.is_stopping:
                    return
                self._process = None
                started = await self._start_locked(self._desired_config)
                delay = _RESTART_RETRY_INITIAL if started else min(delay * 2, _RESTART_RETRY_MAX)


# Keep the independent Linux process oracle runnable with Python 3.11.
async def _finish(operation: Awaitable[_T]) -> _T:  # noqa: UP047
    """Keep the lifecycle lock through spawn or cleanup, including repeated cancellation."""
    task = asyncio.ensure_future(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            if not cancelled:
                raise
    if cancelled:
        if not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return task.result()

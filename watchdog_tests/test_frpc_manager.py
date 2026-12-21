"""Offline frpc release, process and credential boundary checks."""
import asyncio
import hashlib
import importlib.util
import io
import os
import platform
import sys
import tarfile
import types
from pathlib import Path

import pytest

ROOT = Path(os.environ.get(
    "SHC_MANAGER_SOURCE", Path(__file__).resolve().parents[1] / "cloudflared_manager.py"
)).resolve().parent
CONFIG = """serverAddr = "paas-stg-sm-12345678-abcdef01.stg-sm.woowtech.io"
serverPort = 443
auth.method = "token"
auth.token = "private-synthetic-token"
transport.protocol = "wss"
transport.tcpMux = false
transport.tls.enable = true
transport.tls.useSystemCa = true
loginFailExit = false

[[proxies]]
name = "paas-sm-12345678-abcdef01"
type = "http"
subdomain = "paas-sm-12345678-abcdef01"
localIP = "127.0.0.1"
localPort = 8123
requestHeaders.set.x-forwarded-proto = "https"
"""
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux memfd")


class Bus:
    def __init__(self):
        self.listeners = []

    def async_listen_once(self, event, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)

    async def shutdown(self):
        listeners, self.listeners = self.listeners, []
        for callback in listeners:
            await callback(None)


class Response:
    def __init__(self, data=b"", location=None):
        self.data = data
        self.status = 302 if location else 200
        self.headers = {"Location": location}
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        yield self.data[:5]
        yield self.data[5:]


def archive(manager, body, kind=tarfile.REGTYPE):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        member = tarfile.TarInfo(f"{manager._asset}/frpc")
        member.type = kind
        member.size = len(body)
        tar.addfile(member, io.BytesIO(body))
    return buf.getvalue()


@pytest.fixture
def context(monkeypatch, tmp_path):
    for name in ("homeassistant", "homeassistant.core", "homeassistant.const",
                 "homeassistant.helpers", "homeassistant.helpers.aiohttp_client",
                 "frpc_test", "frpc_test.const"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["homeassistant.core"].HomeAssistant = object
    sys.modules["homeassistant.const"].EVENT_HOMEASSISTANT_STOP = "stop"
    sys.modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = lambda h: h
    sys.modules["frpc_test"].__path__ = [str(ROOT)]
    config_spec = importlib.util.spec_from_file_location("frpc_test.woow_config", ROOT / "woow_config.py")
    config = importlib.util.module_from_spec(config_spec)
    monkeypatch.setitem(sys.modules, config_spec.name, config)
    config_spec.loader.exec_module(config)
    spec = importlib.util.spec_from_file_location("frpc_test.manager", ROOT / "frpc_manager.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._START_DELAY = 0.1
    module._RESTART_RETRY_INITIAL = 0.03
    module._RESTART_RETRY_MAX = 0.08

    hass = types.SimpleNamespace(
        bus=Bus(), is_stopping=False, async_add_executor_job=asyncio.to_thread,
        config=types.SimpleNamespace(path=lambda name: str(tmp_path / name)),
        requests=[], replies=[],
    )

    def get(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["auto_decompress"] is False
        hass.requests.append(url)
        return hass.replies.pop(0)

    hass.get = get
    return module, hass


@pytest.fixture
def installed(context, tmp_path, monkeypatch):
    module, hass = context
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    manager = module.FrpcManager(hass, "one")
    # The synthetic connector also echoes its input to both streams. Neither
    # output may reach logs. Only digests and PIDs are recorded.
    record = tmp_path / "receipts"
    program = f"""#!{sys.executable}
import fcntl, hashlib, os, sys, time
fd = int(sys.argv[-1].split('/')[-1])
assert fcntl.fcntl(fd, getattr(fcntl, "F_GET_SEALS", 1034)) & 15 == 15
assert 'memfd:' in os.readlink(sys.argv[-1])
data = open(sys.argv[-1], 'rb').read()
assert data and data not in open('/proc/self/cmdline','rb').read()
assert b'private-synthetic' not in open('/proc/self/environ','rb').read()
os.write(1, data)
os.write(2, data)
with open({str(record)!r}, 'a') as log:
    print(os.getpid(), hashlib.sha256(data).hexdigest(), file=log)
time.sleep(60)
"""
    data = archive(manager, program.encode())
    module._SHA256["amd64"] = hashlib.sha256(data).hexdigest()
    hass.replies.append(Response(data))
    return manager, record


@pytest.mark.parametrize("machine,arch", [("x86_64", "amd64"), ("aarch64", "arm64")])
def test_release_pins_cache_integrity_and_entry_cleanup(context, monkeypatch, machine, arch):
    module, hass = context
    monkeypatch.setattr(platform, "machine", lambda: machine)
    mgr = module.FrpcManager(hass, "one")
    other = module.FrpcManager(hass, "two")
    data = archive(mgr, b"synthetic")
    location = "https://release-assets.githubusercontent.com/download"
    hass.replies.extend([Response(data), Response(location=location), Response(data)])

    async def scenario():
        assert not await mgr.ensure_binary()
        assert not mgr._archive_path.exists()
        module._SHA256[arch] = hashlib.sha256(data).hexdigest()
        assert await mgr.ensure_binary()
        assert await mgr.ensure_binary()
        url = f"https://github.com/fatedier/frp/releases/download/v0.72.0/frp_0.72.0_linux_{arch}.tar.gz"
        assert hass.requests == [url, url, location]
        other._archive_path.write_bytes(b"other")
        mgr._archive_path.write_bytes(b"corrupt")
        assert not await mgr.start_tunnel(CONFIG)
        assert not mgr.has_cutoff_target
        await mgr.cleanup_binary()
        assert not mgr._archive_path.exists()
        assert other._archive_path.read_bytes() == b"other"

    asyncio.run(scenario())


def test_unsupported_redirect_size_and_symlink(context, monkeypatch):
    module, hass = context
    monkeypatch.setattr(platform, "machine", lambda: "unknown")
    assert not asyncio.run(module.FrpcManager(hass, "one").ensure_binary())
    assert not hass.requests
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    mgr = module.FrpcManager(hass, "one")
    data = archive(mgr, b"", tarfile.SYMTYPE)
    module._SHA256["arm64"] = hashlib.sha256(data).hexdigest()
    hass.replies.extend([Response(location="https://example.invalid/other"), Response(data), Response(data)])
    assert not asyncio.run(mgr.ensure_binary())
    assert len(hass.requests) == 1
    module._MAX_ARCHIVE = len(data) - 1
    assert not asyncio.run(mgr.ensure_binary())
    module._MAX_ARCHIVE = len(data)
    assert asyncio.run(mgr.ensure_binary())
    assert not asyncio.run(mgr.start_tunnel(CONFIG))
    assert not mgr.has_cutoff_target


async def until(test):
    async with asyncio.timeout(5):
        while not test():
            await asyncio.sleep(0.01)


def test_memfd_rotation_restart_and_shutdown(installed, monkeypatch, caplog, tmp_path):
    manager, record = installed
    monkeypatch.setenv("DO_NOT_INHERIT", "private-synthetic-token")
    seen = []
    unsubscribe = manager.async_add_state_listener(lambda: seen.append(manager.is_running))
    rotated = CONFIG.replace("private-synthetic-token", "private-synthetic-rotated")

    async def scenario():
        try:
            assert await manager.ensure_binary()
            assert all(await asyncio.gather(*(manager.start_tunnel(CONFIG) for _ in range(3))))
            await until(lambda: record.exists() and len(record.read_text().splitlines()) == 1)
            first = manager._process
            first.kill()
            await first.wait()
            await until(lambda: record.exists() and len(record.read_text().splitlines()) >= 2)
            assert manager.is_running and manager._process.pid != first.pid
            previous = manager._process
            assert await manager.start_tunnel(rotated)
            assert previous.returncode is not None
            await until(lambda: len(record.read_text().splitlines()) == 3)
            assert await manager.reset_tunnel() == (True, True)
            await until(lambda: len(record.read_text().splitlines()) == 4)
            assert [line.split()[1] for line in record.read_text().splitlines()] == [
                hashlib.sha256(s.encode()).hexdigest() for s in (CONFIG, CONFIG, rotated, rotated)
            ]
            manager.hass.is_stopping = True
            await manager.hass.bus.shutdown()
            assert not manager.is_running and not manager.has_cutoff_target
            assert not manager.hass.bus.listeners
            assert True in seen and seen[-1] is False
            unsubscribe()
        finally:
            await manager.stop_tunnel()

    asyncio.run(scenario())
    assert "private-synthetic" not in caplog.text
    assert all(b"private-synthetic-token" not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())


def test_invalid_replacement_and_stop_during_retry(installed, context):
    manager, record = installed
    module, _ = context

    async def scenario():
        try:
            assert await manager.ensure_binary()
            assert await manager.start_tunnel(CONFIG)
            await until(lambda: record.exists() and record.stat().st_size > 0)
            assert not await manager.start_tunnel(CONFIG + 'adminAddr = "0.0.0.0"\n')
            assert not manager.has_cutoff_target
            assert not manager.hass.bus.listeners
            assert await manager.start_tunnel(CONFIG)
            await until(lambda: len(record.read_text().splitlines()) == 2)
            child = manager._process
            child.kill()
            await child.wait()
            await manager.stop_tunnel()
            await asyncio.sleep(2 * module._RESTART_RETRY_MAX)
            assert len(record.read_text().splitlines()) == 2
            assert not manager.has_cutoff_target
        finally:
            await manager.stop_tunnel()

    asyncio.run(scenario())


def test_stop_during_watchdog_spawn_reaps_replacement(installed, monkeypatch):
    """A stop after revocation must also cover a restart already in flight."""
    manager, _ = installed
    spawn = manager._spawn

    async def scenario():
        spawned, release = asyncio.Event(), asyncio.Event()

        async def pause_replacement(config):
            await spawn(config)
            spawned.set()
            await release.wait()

        try:
            assert await manager.ensure_binary()
            assert await manager.start_tunnel(CONFIG)
            watcher = manager._watchdog_task
            monkeypatch.setattr(manager, "_spawn", pause_replacement)
            first = manager._process
            first.kill()
            await first.wait()
            await asyncio.wait_for(spawned.wait(), 5)
            replacement = manager._process
            assert replacement is not first and manager.is_running

            stop = asyncio.create_task(manager.stop_tunnel())
            await asyncio.sleep(0)
            assert not stop.done()
            release.set()
            assert await asyncio.wait_for(stop, 5)
            assert replacement.returncode is not None
            assert watcher.done() and not manager.has_cutoff_target
            assert not manager.hass.bus.listeners
        finally:
            release.set()
            await manager.stop_tunnel()

    asyncio.run(scenario())


def test_cancel_during_spawn_retains_ownership(installed, monkeypatch):
    manager, _ = installed
    spawn = asyncio.create_subprocess_exec

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        children = []

        async def paused(*args, **kwargs):
            child = await spawn(*args, **kwargs)
            children.append(child)
            started.set()
            await release.wait()
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", paused)
        assert await manager.ensure_binary()
        task = asyncio.create_task(manager.start_tunnel(CONFIG))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children[0].returncode is not None
        assert not manager.has_cutoff_target and not manager.hass.bus.listeners

    asyncio.run(scenario())


def test_offline_real_frpc(context, monkeypatch):
    """Optional local AMD64 oracle. No release download or external endpoint."""
    module, hass = context
    release = Path(os.environ.get("WOOW_FRPC_TEST_ARCHIVE", ""))
    if platform.machine() != "x86_64" or not release.is_file():
        pytest.skip("no local official amd64 archive")
    manager = module.FrpcManager(hass, "real")
    manager._archive_path.parent.mkdir()
    manager._archive_path.symlink_to(release.resolve())
    # Only this offline fixture can dial a loopback socket instead of a real tenant.
    loopback = CONFIG.replace("paas-stg-sm-12345678-abcdef01.stg-sm.woowtech.io", "127.0.0.1")
    module._START_DELAY = 0.4

    async def scenario():
        connected = asyncio.Event()

        async def accept(reader, writer):
            try:
                if await reader.read(1):
                    connected.set()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(accept, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        local = loopback.replace("serverPort = 443", f"serverPort = {port}")
        module.validate_config(CONFIG)
        monkeypatch.setattr(module, "validate_config", lambda text: {local: None}[text])
        try:
            assert await manager.ensure_binary()
            assert not hass.requests
            assert await manager.start_tunnel(local)
            await asyncio.wait_for(connected.wait(), 4)
            proc = Path(f"/proc/{manager._process.pid}")
            with (proc / "exe").open("rb") as image:
                assert hashlib.file_digest(image, "sha256").hexdigest() == (
                    "522352244a4872beaa0ad6fa136c8cc8d2e993e72bcf49f9c8a1d9683770d80e"
                )
            assert b"private-synthetic" not in (proc / "cmdline").read_bytes()
            assert b"private-synthetic" not in (proc / "environ").read_bytes()
        finally:
            server.close()
            await server.wait_closed()
            assert await manager.stop_tunnel()
            await manager.cleanup_binary()

    asyncio.run(scenario())


def test_retry_checks_archive_again_and_recovers(installed, monkeypatch):
    manager, record = installed
    original = manager._read_archive
    attempts = []

    def transient_failure():
        attempts.append(1)
        return None if len(attempts) < 3 else original()

    async def scenario():
        try:
            assert await manager.ensure_binary()
            assert await manager.start_tunnel(CONFIG)
            await until(lambda: record.exists() and record.stat().st_size > 0)
            child = manager._process
            monkeypatch.setattr(manager, "_read_archive", transient_failure)
            child.kill()
            await child.wait()
            await until(lambda: len(record.read_text().splitlines()) == 2)
            assert len(attempts) == 3
            assert manager.is_running and manager._process.pid != child.pid
        finally:
            await manager.stop_tunnel()

    asyncio.run(scenario())


def test_exit_must_be_confirmed_before_new_start(context):
    module, hass = context
    manager = module.FrpcManager(hass, "one")
    signals = []

    async def timeout():
        raise TimeoutError

    child = types.SimpleNamespace(
        returncode=None, terminate=lambda: signals.append("term"),
        kill=lambda: signals.append("kill"), wait=timeout,
    )
    manager._process = child
    manager._desired_config = CONFIG

    async def scenario():
        assert not await manager.stop_tunnel()
        assert signals == ["term", "kill"]
        assert manager.has_cutoff_target
        assert not await manager.start_tunnel(CONFIG)
        assert manager._process is child
        child.returncode = -9
        assert await manager.stop_tunnel()
        assert not manager.has_cutoff_target

    asyncio.run(scenario())


def test_shutdown_races_spawn(installed, monkeypatch):
    manager, _ = installed
    original = manager._spawn

    async def shutdown_after_spawn(config):
        await original(config)
        manager.hass.is_stopping = True

    monkeypatch.setattr(manager, "_spawn", shutdown_after_spawn)

    async def scenario():
        assert await manager.ensure_binary()
        assert not await manager.start_tunnel(CONFIG)
        assert not manager.has_cutoff_target
        assert not manager.hass.bus.listeners
        assert not await manager.start_tunnel(CONFIG)

    asyncio.run(scenario())

def test_kernel_seals_without_python_symbols(context, monkeypatch):
    import fcntl

    module, _ = context
    for name in ("F_ADD_SEALS", "F_GET_SEALS", "F_SEAL_WRITE", "F_SEAL_GROW",
                 "F_SEAL_SHRINK", "F_SEAL_SEAL"):
        monkeypatch.delattr(fcntl, name, raising=False)
    with module._memfd("synthetic") as handle:
        handle.write(b"synthetic")
        module._seal(handle)
        assert fcntl.fcntl(handle, 1034) & 15 == 15
        with pytest.raises(PermissionError):
            os.write(handle.fileno(), b"changed")

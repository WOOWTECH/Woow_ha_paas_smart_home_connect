"""Offline contract tests. Run python3 -B scripts/test_woow_config.py."""

from __future__ import annotations

import sys
import unittest
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch


def load_modules():
    """Use the real client and constants without loading HA or integration setup."""
    package = ModuleType("_woow_test")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    mocks = {
        "_woow_test": package,
        "homeassistant.const": SimpleNamespace(Platform=SimpleNamespace(SENSOR="sensor")),
        "homeassistant.helpers.config_entry_oauth2_flow": SimpleNamespace(OAuth2Session=object),
    }
    with patch.dict(sys.modules, mocks):
        api = import_module("_woow_test.api_client")
        config = import_module("_woow_test.woow_config")
        const = import_module("_woow_test.const")
    return api, config, const


api, config, const = load_modules()
STG = "https://stg.woowtech.io"
PROD = "https://aiot.woowtech.io"
SECRET = "synthetic_only-0123456789="
NAME = "paas-sm-1234abcd-deadbeef"


def fixture(origin=PROD, domain="wt-sm.woowtech.io"):
    domain = "stg-sm.woowtech.io" if origin == STG else domain
    server = NAME.replace("paas-", "paas-stg-") if origin == STG else NAME
    addr = f"{server}.{domain}"
    return {
        "transport": "woow_tunnel",
        "server_addr": addr,
        "server_port": 443,
        "protocol": "wss",
        "public_url": f"https://{NAME}.{domain}",
        "client_config": f'''serverAddr = "{addr}"
serverPort = 443
auth.method = "token"
auth.token = "{SECRET}"
transport.protocol = "wss"
transport.tcpMux = false
transport.tls.enable = true
transport.tls.useSystemCa = true
loginFailExit = false

[[proxies]]
name = "{NAME}"
type = "http"
subdomain = "{NAME}"
localIP = "127.0.0.1"
localPort = 8123
requestHeaders.set.x-forwarded-proto = "https"
''',
    }


class TestConfig(unittest.TestCase):
    def test_pinned_environments(self):
        for origin in (STG, PROD):
            data = fixture(origin)
            with patch.object(const, "API_BASE_URL", origin):
                self.assertIsNone(config.validate_config(data["client_config"]))
                self.assertEqual(config.validate_response(data), data)
                other = fixture(STG if origin == PROD else PROD)
                with self.assertRaises(ValueError):
                    config.validate_response(other)
        with (
            patch.object(const, "API_BASE_URL", "https://stg.woowtech.io.invalid"),
            self.assertRaises(ValueError),
        ):
            config.validate_response(fixture(STG))

    def test_production_accepts_old_and_new_domain(self):
        for domain in ("wt-sm.woowtech.io", "sm.woowtech.io"):
            data = fixture(PROD, domain)
            with self.subTest(domain=domain), patch.object(const, "API_BASE_URL", PROD):
                self.assertEqual(config.validate_response(data), data)
                # Every field must use the same domain.
                other = "sm.woowtech.io" if domain.startswith("wt-") else "wt-sm.woowtech.io"
                for key in ("server_addr", "public_url"):
                    mixed = {**data, key: fixture(PROD, other)[key]}
                    with self.assertRaises(ValueError):
                        config.validate_response(mixed)
            with patch.object(const, "API_BASE_URL", STG), self.assertRaises(ValueError):
                config.validate_response(data)
        text = fixture(PROD, "sm.woowtech.io")["client_config"]
        for bad in ("sa.woowtech.io", "x-sm.woowtech.io", "a.sm.woowtech.io", "sm.woowtech.io.invalid"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config.validate_config(text.replace("sm.woowtech.io", bad))
        # A staging server name never pairs with a production domain.
        with self.assertRaises(ValueError):
            config.validate_config(text.replace("paas-sm-", "paas-stg-sm-", 1))

    def test_only_original_toml(self):
        text = fixture()["client_config"]
        mutations = (
            ("wt-sm.woowtech.io", "wt-sm.woowtech.io.invalid"),
            ("wt-sm.woowtech.io", "stg-sm.woowtech.io"),
            ("paas-sm-", "paas-stg-sm-"),
            ("paas-sm-", "paas-sa-"),
            ("serverPort = 443", "serverPort = 8443"),
            ("auth.method", "authXmethod"),
            ("auth.token", "auth.oidc"),
            (SECRET, "short"),
            (SECRET, "x" * 257),
            (SECRET, "{{ .Envs.LOCAL_SECRET }}"),
            ("wss", "ws"),
            ("tcpMux = false", "tcpMux = true"),
            ("tls.enable = true", "tls.enable = false"),
            ("tls.useSystemCa = true", "tls.useSystemCa = false"),
            ("loginFailExit = false", "loginFailExit = true"),
            ("127.0.0.1", "127.0.0.2"),
            ("127.0.0.1", "localhost"),
            ("8123", "22"),
            ('type = "http"', 'type = "tcp"'),
            ('name = "paas-sm-1234abcd', 'name = "paas-sm-aaaaaaaa'),
            ('subdomain = "paas-sm-1234abcd', 'subdomain = "paas-sm-aaaaaaaa'),
            ('"https"', '"http"'),
            ("[[proxies]]", 'includes = ["*.toml"]\n[[proxies]]'),
            ("[[proxies]]", 'transport.tls.trustedCaFile = "/tmp/test"\n[[proxies]]'),
            ("\n", "\r\n"),
        )
        invalid = [text.replace(before, after) for before, after in mutations]
        invalid.extend([
            None, b"", {}, text[:-1], text + "\n", text + "# comment\n",
            text + 'plugin.type = "http_proxy"\n',
            text + "[[proxies]]" + text.split("[[proxies]]")[1],
            text.replace("1234abcd", "1234ABCD"),
            text.replace("1234abcd", "1234abc"),
        ])
        for index, bad in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(ValueError) as caught:
                config.validate_config(bad)
            self.assertNotIn(SECRET, str(caught.exception))

    def test_response_contract(self):
        data = fixture()
        invalid = [None, [], {"data": data}, {**data, "extra": SECRET}]
        invalid.extend({k: v for k, v in data.items() if k != key} for key in data)
        invalid.extend({**data, key: value} for key, value in (
            ("transport", "cloudflare"), ("server_port", 443.0),
            ("server_port", "443"), ("protocol", "ws"),
            ("server_addr", data["server_addr"].replace("1234abcd", "ffffffff")),
            ("public_url", data["public_url"] + "/" + SECRET),
            ("public_url", data["public_url"].replace("https:", "http:")),
            ("public_url", data["public_url"].replace("deadbeef", "eeeeeeee")),
            ("client_config", data["client_config"] + SECRET),
        ))
        with patch.object(const, "API_BASE_URL", PROD):
            for index, bad in enumerate(invalid):
                with self.subTest(index=index), self.assertRaises(ValueError) as caught:
                    config.validate_response(bad)
                self.assertNotIn(SECRET, str(caught.exception))


class TestClient(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = AsyncMock()
        self.response = self.session.async_request.return_value
        self.response.status = 200
        self.origin = const.API_BASE_URL
        self.client = api.WoowPaasApiClient(self.session, self.origin)
        self.url = self.origin + "/api/smarthome/homes/7/woow-config?instance_uid=HA_1-test"

    async def test_claim_resume_and_release(self):
        self.response.json.return_value = fixture(self.origin)
        with self.assertNoLogs(api.__name__, level="DEBUG"):
            reply = await self.client.get_woow_config(7, "HA_1-test", SECRET)
            self.assertEqual(reply, fixture(self.origin))
            self.session.async_request.assert_awaited_once_with("POST", self.url, allow_redirects=False)
            await self.client.get_woow_config(7, "HA_1-test", resume_only=True)
            self.session.async_request.assert_awaited_with(
                "POST", self.url + "&resume_only=1", allow_redirects=False
            )
            self.response.json.return_value = {"binding_state": "unbound"}
            reply = await self.client.release_woow_config(7, "HA_1-test")
            self.assertEqual(reply, {"binding_state": "unbound"})
            self.session.async_request.assert_awaited_with("DELETE", self.url, allow_redirects=False)
        self.assertEqual(self.session.async_request.await_count, 3)

    async def test_claim_and_resume_reject_direct_or_extra_camera_proxy(self):
        """A camera viewed through HA needs no separate connector target."""
        home = fixture(self.origin)
        text = home["client_config"]
        camera = text.replace("127.0.0.1", "192.0.2.10").replace("8123", "554")
        _, separator, proxy = camera.partition("[[proxies]]")
        for kind, config_text in (
            ("camera_address", text.replace("127.0.0.1", "192.0.2.10")),
            ("camera_port", text.replace("8123", "554")),
            ("extra_proxy", text + separator + proxy.replace(NAME, "camera")),
        ):
            for resume in (False, True):
                with self.subTest(kind=kind, resume=resume):
                    self.session.async_request.reset_mock()
                    self.response.json.return_value = {**home, "client_config": config_text}
                    with self.assertRaises(ValueError) as caught:
                        await self.client.get_woow_config(7, "HA_1-test", resume_only=resume)
                    self.assertNotIn(SECRET, str(caught.exception))
                    url = self.url + ("&resume_only=1" if resume else "")
                    self.session.async_request.assert_awaited_once_with(
                        "POST", url, allow_redirects=False
                    )

    async def test_reject_invalid_request_before_oauth(self):
        for invalid in ("", None, "abc\n", "x" * 65, "臺", "a&resume_only=1"):
            with self.assertRaises(ValueError):
                await self.client.get_woow_config(7, invalid)
            with self.assertRaises(ValueError):
                await self.client.release_woow_config(7, invalid)
        for invalid in (True, 0, -1, "7"):
            with self.assertRaises(ValueError):
                await self.client.get_woow_config(invalid, "uid")
        with self.assertRaises(ValueError):
            await self.client.get_woow_config(7, "uid", resume_only=1)
        for origin in ("http://aiot.woowtech.io", "https://aiot.woowtech.io.invalid",
                       STG if self.origin == PROD else PROD):
            with self.assertRaises(ValueError):
                await api.WoowPaasApiClient(self.session, origin).get_woow_config(7, "uid")
        self.session.async_request.assert_not_called()

    async def test_errors_cannot_echo_secrets_or_fallback(self):
        cases = (
            (409, "already_bound", api.AlreadyBoundError),
            (409, "not_the_holder", api.ApiError),
            (409, "service_unavailable", api.ApiError),
            (409, "unsupported_transport", api.ApiError),
            (409, SECRET, api.ApiError),
            (403, "insufficient_role", api.InsufficientRoleError),
            (401, "Unauthorized", api.AuthenticationError),
            (404, "Not Found", api.InstanceGoneError),
            (307, SECRET, api.ApiError),
        )
        with self.assertNoLogs(api.__name__, level="DEBUG"):
            for status, error, expected in cases:
                self.response.status = status
                self.response.json.return_value = {
                    "error": error, "detail": SECRET, "bound_to": SECRET, "bound_at": SECRET,
                }
                with self.assertRaises(expected) as caught:
                    await self.client.get_woow_config(7, "uid", resume_only=True)
                self.assertIs(type(caught.exception), expected)
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn(SECRET, repr(caught.exception))
                self.assertNotIn(SECRET, repr(vars(caught.exception)))
            self.assertEqual(self.session.async_request.await_count, len(cases))

    async def test_release_conflict_never_reclaims_or_falls_back(self):
        self.response.status = 409
        self.response.json.return_value = {"error": "not_the_holder", "detail": SECRET}
        with self.assertRaises(api.ApiError) as caught:
            await self.client.release_woow_config(7, "HA_1-test")
        self.assertEqual(caught.exception.status, 409)
        self.assertNotIn(SECRET, str(caught.exception))
        self.session.async_request.assert_awaited_once_with("DELETE", self.url, allow_redirects=False)

    async def test_invalid_success_and_transport_errors(self):
        self.response.json.return_value = {**fixture(self.origin), "extra": SECRET}
        with self.assertRaises(ValueError):
            await self.client.get_woow_config(7, "uid")
        for reply in ({"binding_state": "claimed"}, {"binding_state": "unbound", "extra": SECRET}, None):
            self.response.json.return_value = reply
            with self.assertRaises(ValueError):
                await self.client.release_woow_config(7, "uid")
        self.response.json.side_effect = ValueError(SECRET)
        with self.assertRaises(ValueError) as caught:
            await self.client.get_woow_config(7, "uid")
        self.assertIsNone(caught.exception.__context__)
        self.session.async_request.side_effect = RuntimeError(SECRET)
        with self.assertRaises(api.ApiError) as caught:
            await self.client.get_woow_config(7, "uid")
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn(SECRET, str(caught.exception))


if __name__ == "__main__":
    unittest.main()

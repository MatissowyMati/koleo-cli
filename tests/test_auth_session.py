import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from koleo import api, mcp


class AuthSessionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.token_file = os.path.join(self._tmp.name, "token.json")
        self._orig_token_file = api.TOKEN_FILE
        api.TOKEN_FILE = self.token_file

    def tearDown(self):
        api.TOKEN_FILE = self._orig_token_file
        self._tmp.cleanup()

    def test_env_token_logs_in_automatically(self):
        with patch.dict(os.environ, {"KOLEO_TOKEN": "tok-from-env"}, clear=False):
            client = api.KoleoClient()
            self.assertEqual(client.token, "tok-from-env")
            self.assertEqual(client.auth_source, "env_token")
            status = client.status(verify=False)
            self.assertTrue(status["logged_in"])
            self.assertEqual(status["auth_source"], "env_token")

    def test_mcp_initialize_auto_logins_from_env_credentials(self):
        calls = []

        def fake_urlopen(req, timeout=20):
            url = req.full_url
            calls.append(url)
            body = json.dumps({
                "access_token": "fresh-access",
                "refresh_token": "fresh-refresh",
                "expires_in": 3600,
                "created_at": int(time.time()),
            }).encode("utf-8")

            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): pass
                def read(self): return body

            return Resp()

        with patch.dict(os.environ, {"KOLEO_USER": "u@example.com", "KOLEO_PASS": "secret"}, clear=False), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            resp = mcp.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            self.assertEqual(resp["result"]["protocolVersion"], mcp.PROTOCOL_VERSION)
            self.assertTrue(any("oauth/token" in u for u in calls))
            meta = api.load_token_meta()
            self.assertEqual(meta["token"], "fresh-access")
            self.assertEqual(meta["refresh_token"], "fresh-refresh")
            self.assertEqual(meta["email"], "u@example.com")

    def test_expired_token_refreshes_automatically(self):
        api.save_token("old-tok", email="u@example.com", refresh_token="rt-123", expires_at=time.time() - 10)
        seen_payloads = []

        def fake_request(self_client, method, path, payload=None, params=None, auth=True, raw=False):
            seen_payloads.append((path, payload))
            return {"access_token": "new-tok", "refresh_token": "rt-456", "expires_in": 7200}

        with patch.object(api.KoleoClient, "_request", fake_request), \
             patch.dict(os.environ, {"KOLEO_TOKEN": ""}, clear=False):
            client = api.KoleoClient()
            self.assertTrue(client.ensure_auth())
            self.assertEqual(client.token, "new-tok")
            self.assertEqual(client.auth_source, "refresh_token")
            self.assertEqual(seen_payloads[0][0], "oauth/token")
            self.assertEqual(seen_payloads[0][1]["grant_type"], "refresh_token")
            self.assertEqual(seen_payloads[0][1]["refresh_token"], "rt-123")

    def test_keychain_fallback_and_logout_cleanup(self):
        with patch("koleo.api.load_keychain_credentials", return_value=("kc@example.com", "pw123")), \
             patch("koleo.api.clear_keychain_credentials", return_value=True) as mock_clear, \
             patch.object(api.KoleoClient, "login", return_value={"logged_in": True}) as mock_login, \
             patch.dict(os.environ, {"KOLEO_TOKEN": "", "KOLEO_USER": "", "KOLEO_PASS": ""}, clear=False):
            client = api.KoleoClient()
            self.assertTrue(client.ensure_auth())
            mock_login.assert_called_once_with("kc@example.com", "pw123", remember=False)
            self.assertEqual(client.auth_source, "keychain")
            out = client.logout()
            self.assertTrue(out["keychain_removed"])
            mock_clear.assert_called_once()

    def test_2fa_error_and_otp_submission(self):
        client = api.KoleoClient(token="")
        with patch.object(client, "_request", side_effect=api.ApiError("HTTP 400: 2fa_required", status=400, body='{"error":"2fa_required"}')):
            with self.assertRaises(api.ApiError) as ctx:
                client.login("u@example.com", "pw")
            self.assertIn("2FA", str(ctx.exception))

        captured = {}

        def ok_req(method, path, payload=None, **kw):
            captured["payload"] = payload
            return {"access_token": "tok-2fa", "expires_in": 3600}

        with patch.object(client, "_request", side_effect=ok_req):
            res = client.login("u@example.com", "pw", otp_code="123456", remember=False)
            self.assertTrue(res["logged_in"])
            self.assertEqual(captured["payload"]["otp_code"], "123456")


if __name__ == "__main__":
    unittest.main()

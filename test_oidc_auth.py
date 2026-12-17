# SPDX-License-Identifier: GPL-3.0-or-later
"""OIDC resource-server auth: JWT validation, metadata, challenge."""

import asyncio
import base64
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

# Loopback JWKS fixture must bypass any ambient proxy configuration.
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

import bridge


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def int_b64url(value):
    return b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


class OidcFixture:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self.key.public_key().public_numbers()
        self.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "test-key",
                    "use": "sig",
                    "alg": "RS256",
                    "n": int_b64url(numbers.n),
                    "e": int_b64url(numbers.e),
                }
            ]
        }
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                base = f"http://127.0.0.1:{fixture.server.server_port}"
                if self.path.endswith("/.well-known/openid-configuration"):
                    body = {
                        "issuer": base + "/realms/codex",
                        "jwks_uri": base + "/realms/codex/certs",
                    }
                elif self.path.endswith("/certs"):
                    body = fixture.jwks
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.issuer = f"http://127.0.0.1:{self.server.server_port}/realms/codex"

    def close(self):
        self.server.shutdown()

    def token(self, key=None, kid="test-key", **claims):
        now = int(time.time())
        payload = {
            "iss": self.issuer,
            "sub": "service-account-weechat-mcp-service",
            "aud": "account",
            "iat": now,
            "exp": now + 3600,
            "azp": "weechat-mcp-service",
        }
        payload.update(claims)
        header = {"alg": "RS256", "typ": "JWT", "kid": kid}
        signing_input = (
            b64url(json.dumps(header).encode())
            + "."
            + b64url(json.dumps(payload).encode())
        ).encode()
        signature = (key or self.key).sign(
            signing_input, padding.PKCS1v15(), hashes.SHA256()
        )
        return signing_input.decode() + "." + b64url(signature)


class OidcAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = OidcFixture()
        cls.auth, cls.settings = bridge.http_settings(
            {
                "MCP_AUTH_MODE": "oidc",
                "OIDC_ISSUER": cls.fixture.issuer,
                "MCP_RESOURCE_URL": "https://weechat.example.test",
            }
        )

    @classmethod
    def tearDownClass(cls):
        cls.fixture.close()

    def verify(self, token):
        return asyncio.run(self.auth.verify_token(token))

    def test_valid_realm_token_accepted(self):
        access = self.verify(self.fixture.token())
        self.assertIsNotNone(access)
        self.assertEqual(access.claims["azp"], "weechat-mcp-service")

    def test_expired_token_rejected(self):
        now = int(time.time())
        self.assertIsNone(
            self.verify(self.fixture.token(iat=now - 7200, exp=now - 3600))
        )

    def test_wrong_issuer_rejected(self):
        self.assertIsNone(
            self.verify(self.fixture.token(iss="https://evil.example/realms/codex"))
        )

    def test_bad_signature_rejected(self):
        self.assertIsNone(self.verify(self.fixture.token(key=self.fixture.other_key)))

    def test_unknown_kid_rejected(self):
        self.assertIsNone(self.verify(self.fixture.token(kid="no-such-key")))

    def test_protected_resource_metadata_route(self):
        routes = self.auth.get_routes(mcp_path="/mcp")
        paths = [route.path for route in routes]
        self.assertTrue(
            any("oauth-protected-resource" in path for path in paths), paths
        )

    def test_oidc_mode_requires_issuer(self):
        for env in (
            {"MCP_AUTH_MODE": "oidc"},
            {"MCP_AUTH_MODE": "oidc", "OIDC_ISSUER": "not-a-url"},
            {
                "MCP_AUTH_MODE": "oidc",
                "OIDC_ISSUER": "https://127.0.0.1:1/realms/codex",
            },
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                bridge.http_settings(env)

    def test_bearer_mode_unchanged(self):
        secret = "x" * 40
        auth, _ = bridge.http_settings({"MCP_AUTH_TOKEN": secret})
        self.assertIsNotNone(asyncio.run(auth.verify_token(secret)))
        self.assertIsNone(asyncio.run(auth.verify_token("wrong")))


if __name__ == "__main__":
    unittest.main()


class OidcHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_and_challenge_over_http(self):
        import httpx2
        from mcp.server.subscriptions import InMemorySubscriptionBus

        fixture = OidcFixture()
        try:
            auth, _ = bridge.http_settings(
                {
                    "MCP_AUTH_MODE": "oidc",
                    "OIDC_ISSUER": fixture.issuer,
                    "MCP_RESOURCE_URL": "https://weechat.example.test",
                }
            )

            class StubBackend:
                events = InMemorySubscriptionBus()

                def on_disconnect(self):
                    pass

                def on_buffer_updated(self, uri):
                    pass

                async def request(self, operation, **params):
                    return []

            server = bridge.create_server(StubBackend(), auth=auth)
            app = server.http_app(path="/mcp")
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(
                transport=transport, base_url="https://weechat.example.test"
            ) as client:
                metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
                if metadata.status_code == 404:
                    metadata = await client.get("/.well-known/oauth-protected-resource")
                self.assertEqual(metadata.status_code, 200, metadata.text)
                document = metadata.json()
                self.assertEqual(document["authorization_servers"], [fixture.issuer])
                self.assertIn("header", document["bearer_methods_supported"])

                denied = await client.post("/mcp", json={})
                self.assertEqual(denied.status_code, 401)
                challenge = denied.headers.get("www-authenticate", "")
                self.assertIn("resource_metadata=", challenge)
        finally:
            fixture.close()

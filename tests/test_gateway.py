import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
try:
    import httpx2 as httpx
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastmcp import Client

    import gateway
except ImportError as e:
    raise unittest.SkipTest(f"run with uv: {e}")

BACKEND = '''
from fastmcp import FastMCP
m = FastMCP("backend")
@m.tool
def look(text: str) -> str:
    return text
@m.tool
def send(text: str) -> str:
    raise SystemExit("must never run")
@m.resource("secret://x")
def secret() -> str:
    return "SECRET"
m.run(transport="stdio", show_banner=False)
'''
KEY, OTHER = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
KEYS = SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=KEY.public_key()))


def token(key=KEY, alg="RS256", drop=(), **changes):
    now = int(time.time())
    claims = {"iss": "https://team.cloudflareaccess.com", "aud": ["app"], "email": "Me@example.com",
              "iat": now, "exp": now + 60, **changes}
    return jwt.encode({k: v for k, v in claims.items() if k not in drop}, key, algorithm=alg)


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / "backend.py"
        script.write_text(BACKEND)
        server = {"command": [sys.executable, str(script)], "tools": ["look"]}
        self.config = {"http": {"hostname": "mcp.example.com"},
                       "servers": {"one": server, "two": {**server, "hide_login_codes": True}}}
        p = mock.patch.object(gateway, "log", lambda m: None)
        p.start()
        self.addCleanup(p.stop)

    async def test_only_listed_tools(self):
        async with Client(gateway.build(self.config)) as c:
            self.assertEqual(sorted(t.name for t in await c.list_tools()), ["one_look", "two_look"])
            self.assertEqual(await c.list_resources(), [])
            said = "Your code is 123456"
            self.assertEqual((await c.call_tool("one_look", {"text": said})).data, said)
            hidden = await c.call_tool("two_look", {"text": said})
            self.assertNotIn("123456", str(hidden))
            for name in ("one_send", "two_send", "send"):
                with self.subTest(name), self.assertRaises(Exception):
                    await c.call_tool(name, {"text": "x"})
            with self.assertRaises(Exception):
                await c.read_resource("secret://one/x")

    async def test_http_needs_a_valid_access_token(self):
        verifier = gateway.AccessVerifier("team", "app", ["me@example.com"], KEYS)
        app = gateway.http_app(gateway.build(self.config), self.config, verifier)
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        base = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}

        async def post(headers, host="mcp.example.com"):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8765") as c:
                return await c.post("/mcp", json=body, headers={**base, "Host": host, **headers})
        h = "Cf-Access-Jwt-Assertion"
        now = int(time.time())
        bad = {
            "no token": {}, "garbage": {h: "x.y.z"},
            "bearer only": {"Authorization": f"Bearer {token()}"},
            "wrong key": {h: token(OTHER)},
            "unsigned": {h: token(None, "none")},
            "wrong application": {h: token(aud=["other"])},
            "wrong team": {h: token(iss="https://evil.cloudflareaccess.com")},
            "expired": {h: token(iat=now - 900, exp=now - 600)},
            "other person": {h: token(email="you@example.com")},
            "no email": {h: token(drop=("email",))},
            "no expiry": {h: token(drop=("exp",))},
        }
        async with app.router.lifespan_context(app):
            for why, headers in bad.items():
                with self.subTest(why):
                    self.assertEqual((await post(headers)).status_code, 403)
            ok = await post({h: token()})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertIn("one_look", ok.text)
            self.assertNotIn("one_send", ok.text)
            self.assertEqual((await post({h: token()}, "evil.example")).status_code, 421)

    def test_http_refuses_to_start_unprotected(self):
        for access in ({}, {"team": "team", "audience": "", "emails": ["a@b.c"]},
                       {"team": "team", "audience": "app", "emails": []},
                       {"team": "evil.com/", "audience": "app", "emails": ["a@b.c"]}):
            with self.subTest(access), self.assertRaises(SystemExit):
                gateway.http_app(None, {**self.config, "cloudflare_access": access})


class CodesTest(unittest.TestCase):
    def test_login_codes_are_hidden(self):
        for text in ("Your verification code is 482913.", "G-482913 is your Google verification code",
                     "Use 482-913 to sign in", "482913\nis your one-time passcode",
                     json.dumps({"body": "Your PIN: 4829"}), "您的验证码是482913"):
            with self.subTest(text):
                self.assertIn("[code hidden]", gateway.hide_codes(text))
                self.assertNotRegex(gateway.hide_codes(text), r"482-?9")

    def test_other_numbers_stay(self):
        for text in ("Dinner at 1830 Oak St?", "Rent is $4500", "Call 415-555-0123",
                     "Your code word is fish. Call +14155550123"):
            with self.subTest(text):
                self.assertEqual(gateway.hide_codes(text), text)


if __name__ == "__main__":
    unittest.main()

import email.message
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claude_docs_mcp as proxy
import claude_docs_sync as cds

TOKEN = "LOGINSECRET"


class Reply(io.BytesIO):
    def __init__(self, data, headers, status=200):
        super().__init__(data)
        self.status, self.headers = status, headers


class FakeNetwork:
    """Stands in for urllib's opener."""

    def __init__(self):
        self.sessions, self.first_session_ended = 0, False

    def open(self, req, timeout=0):
        headers = email.message.Message()
        headers["Content-Type"], headers["Set-Cookie"] = "application/json", "c=COOKIESECRET"
        assert req.get_header("Authorization") == f"Bearer {TOKEN}"

        def fail(status, body):
            raise urllib.error.HTTPError(req.full_url, status, "", headers, io.BytesIO(body))

        if req.full_url.startswith(cds.ARTIFACTS_URL):
            assert req.get_header("X-frame-cp") == "go"
            return Reply(json.dumps(self.artifacts("page_token=NEXT" in req.full_url)).encode(), headers)
        if req.data is None:
            return Reply(json.dumps({"data": [{"id": "mcpsrv_abc", "url": cds.DOCS_URL}]}).encode(), headers)
        msg = json.loads(req.data)
        if msg["method"] == "initialize":
            self.sessions += 1
            headers["Mcp-Session-Id"] = f"s{self.sessions}"
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
        elif "id" not in msg:
            return Reply(b"", headers, 202)
        elif self.first_session_ended and req.get_header("Mcp-session-id") == "s1":
            fail(404, b"gone")
        elif msg["method"] == "tools/list":
            result = {"tools": [{"name": "read", "description": "Read", "inputSchema": {"type": "object"}},
                                {"name": "update", "inputSchema": {"type": "object"}}]}
        elif msg["params"]["name"] == "broken":
            fail(400, b'{"error": "bad"}')
        elif msg["params"]["name"] == "update":
            args = msg["params"]["arguments"]
            assert "session_uri" not in args
            ack = {"verdict": args["verdict"], "rev": 7, "xml": "PRIVATE TEXT", **args.get("extra", {})}
            result = {"content": [{"type": "text", "text": "a notice\n" + json.dumps(ack)}],
                      "_meta": {"anthropic/docsTarget": {"docs": ["d1"]}}}
        else:
            result = {"content": [{"type": "text", "text": json.dumps({
                "verdict": "allow", "note": "PRIVATE TEXT", "uploadToken": "UPLOADSECRET",
                "tabs": {"6e2b5adf-2b59": {"name": "x"}}}) + "\n\nprose"}]}
        return Reply(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode(), headers)

    @staticmethod
    def artifacts(second_page):
        def row(i, title, kind="Docs", rel="mine"):
            return {"id": i, "title": title, "type_title": kind, "rel": rel,
                    "thumbnail_url": "https://example.com/t?__frame_t=THUMBSECRET&w=1"}
        if second_page:
            return {"artifacts": [row("d3", "Budget memo", rel="shared")], "next_page_token": None}
        return {"artifacts": [row("d1", "Budget"), row("d2", "Budget 2027"), row("p1", "Budget page", None)],
                "next_page_token": "NEXT"}


def call(i, name, **arguments):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


class ProxyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.net = Path(tmp.name), FakeNetwork()
        for target, name, new in (
                (cds, "OPENER", self.net), (cds, "get_token", lambda: TOKEN),
                (cds, "http", proxy.recorded_http), (cds, "log", lambda m: None),
                (proxy, "RECORDER", proxy.Recorder(self.dir))):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.server = proxy.Server(None)
        out = self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(list(out), [0])

    def send(self, *messages):
        self.server.stdout = io.StringIO()
        self.server.run([json.dumps(m) + "\n" for m in messages])
        return {m["id"]: m for m in map(json.loads, self.server.stdout.getvalue().splitlines())}

    def test_forwards_and_adds_tools(self):
        out = self.send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, call(2, "read"), call(3, "broken"))
        self.assertEqual([t["name"] for t in out[1]["result"]["tools"]], ["read", "update", "list_docs", "sync_to_markdown"])
        self.assertEqual(["session_uri" in t["inputSchema"].get("properties", {}) for t in out[1]["result"]["tools"]],
                         [False, True, False, False])
        self.assertIn("PRIVATE TEXT", out[2]["result"]["content"][0]["text"])
        self.assertIn("HTTP 400", out[3]["error"]["message"])

    def test_starts_a_new_session_when_one_ends(self):
        self.net.first_session_ended = True
        self.assertIn("result", self.send(call(1, "read"))[1])
        self.assertEqual(self.net.sessions, 2)

    def test_list_docs_pages_and_filters(self):
        out = self.send(call(1, "list_docs", query="BUDGET"))[1]["result"]["content"][0]["text"]
        self.assertEqual([d["id"] for d in json.loads(out)["docs"]], ["d1", "d2", "d3"])

    def test_resolve_doc_by_title(self):
        self.assertEqual(cds.resolve_doc(TOKEN, "budget"), "d1")
        self.assertEqual(cds.resolve_doc(TOKEN, "memo"), "d3")
        for bad in ("get", "nothing like it", "", " ", "https://example.com/x"):
            with self.subTest(bad), self.assertRaises(cds.SyncError):
                cds.resolve_doc(TOKEN, bad)

    def test_bad_sync_arguments_are_tool_errors(self):
        out = self.send(call(1, "sync_to_markdown", doc="budget", out_dir="relative"), call(2, "sync_to_markdown"))
        self.assertTrue(out[1]["result"]["isError"] and out[2]["result"]["isError"])
        self.assertEqual(out[1]["result"]["resultType"], "complete")

    def test_edits_are_logged_with_their_session(self):
        uri = "https://claude.ai/code/session_x"
        self.server.up.init = {"params": {"clientInfo": {"name": "Gemini"}}}
        agy = call(4, "update", verdict="allow")
        agy["params"]["_meta"] = {"io.modelcontextprotocol/clientInfo": {"name": "agy"},
                                  "antigravity.google/conversation_id": "c1"}
        for m in (call(1, "update", verdict="allow", session_uri=uri), call(2, "update", verdict="deny"),
                  call(3, "update", verdict="allow", extra={"replayed": True}), agy):
            self.assertIn("result", self.send(m)[m["id"]])
        text = (self.dir / "edits.jsonl").read_text()
        self.assertNotIn("PRIVATE TEXT", text)
        self.assertEqual([(e["app"], e["session_uri"], e["conversation_id"], e["docs"], e["rev"])
                          for e in map(json.loads, text.splitlines())],
                         [("Gemini", uri, None, ["d1"], 7), ("agy", None, "c1", ["d1"], 7)])

    def test_the_record_has_no_credentials(self):
        self.send(call(1, "read"), call(2, "broken"), call(3, "list_docs"))
        log, doc = ((self.dir / f).read_text() for f in ("requests.jsonl", "API.md"))
        for secret in (TOKEN, "COOKIESECRET", "UPLOADSECRET", "THUMBSECRET"):
            self.assertNotIn(secret, log + doc)
        self.assertNotIn("PRIVATE TEXT", doc)
        for expected in ("<id>", "{server_id}", "tools/call broken", "List artifacts"):
            self.assertIn(expected, doc)
        self.assertEqual((self.dir / "requests.jsonl").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

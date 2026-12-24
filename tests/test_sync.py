import base64
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claude_docs_sync as cds

DOC = "0f8fad5b-d9cb-469f-a165-70867728950e"


def base58(value):
    n, out = uuid.UUID(value).int, ""
    while n:
        n, r = divmod(n, 58)
        out = cds.BASE58[r] + out
    return out


class FakeDocs:
    """Stands in for the server, below the MCP layer."""

    def __init__(self):
        self.tabs = {"a": ["Notes", 5, b"notes\n"], "b": ["Plan", 7, b"v1\n"]}
        self.exports, self.sse = [], True

    def http(self, url, headers, body=None):
        if body is None:
            return {}, json.dumps({"data": [{"id": "srv", "url": cds.DOCS_URL}]})
        assert url.endswith("/v1/mcp/srv") and headers["X-Mcp-Client-Session-Id"]
        if "id" not in body:
            return {}, ""
        result = {"protocolVersion": "2025-06-18"}
        if body["method"] == "tools/call":
            reply = json.dumps(self.call(body["params"]["name"], body["params"]["arguments"]))
            result = {"content": [{"type": "text", "text": "<notice/>"},
                                  {"type": "text", "text": reply + "\n\nProse after the JSON."}]}
        msg = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result})
        if self.sse:
            return {"Content-Type": "text/event-stream"}, f"event: message\ndata: {msg}\n\n"
        return {"Content-Type": "application/json"}, msg

    def call(self, tool, args):
        if tool == "export":
            _, rev, data = self.tabs[args["file"]]
            self.exports.append(args["file"])
            return {"verdict": "allow", "rev": rev,
                    "data": {"bytes": len(data), "bytes_b64": base64.b64encode(data).decode()}}
        if args["ref"]["object"] == "project":
            return {"verdict": "allow", "files": [
                {"id": i, "name": t[0], "content": {"id": i, "engine": "prose"}}
                for i, t in self.tabs.items()]}
        return {"verdict": "allow", "rev": self.tabs[args["ref"]["id"]][1]}


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDocs()
        for name, new in (("http", self.fake.http), ("log", lambda m: None)):
            p = mock.patch.object(cds, name, new)
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out, self.state, self.docs = Path(tmp.name), {"doc": DOC}, cds.Docs("token")
        self.assertEqual(self.sync(), 2)

    def sync(self):
        return cds.sync(self.docs, DOC, self.out, self.state)

    def test_unchanged_tabs_are_not_exported_again(self):
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.fake.exports, ["a", "b"])
        self.assertEqual((self.out / "Notes.md").read_bytes(), b"notes\n")

    def test_only_the_changed_tab_is_exported(self):
        self.fake.sse = False
        self.fake.tabs["b"][1:] = [8, b"v2\n"]
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.fake.exports, ["a", "b", "b"])
        self.assertEqual((self.out / "Plan.md").read_bytes(), b"v2\n")

    def test_local_edits_are_kept(self):
        (self.out / "Plan.md").write_bytes(b"mine")
        self.fake.tabs["b"][1:] = [8, b"v2\n"]
        self.sync()
        self.assertEqual([p.read_bytes() for p in self.out.glob("Plan.local-*.md")], [b"mine"])
        self.assertEqual((self.out / "Plan.md").read_bytes(), b"v2\n")

    def test_renamed_tab_renames_its_file(self):
        self.fake.tabs["b"][0] = "Plan: new"
        self.sync()
        self.assertEqual(sorted(p.name for p in self.out.glob("*.md")), ["Notes.md", "Plan_ new.md"])

    def test_a_folder_holds_one_doc(self):
        with self.assertRaises(SystemExit):
            cds.load_state(self.out, "another-doc")


class ParsingTest(unittest.TestCase):
    def test_doc_id(self):
        for link in (DOC, f"https://claude.ai/code/artifact/My-title-{DOC}",
                     f"https://claude.ai/artifact/{base58(DOC)}#tab"):
            self.assertEqual(cds.doc_id(link), DOC)
        for title in ("Untitled", "Budget", "My plan for the year", ""):
            self.assertIsNone(cds.doc_id(title))

    def test_a_refusal_is_an_error(self):
        with self.assertRaises(cds.SyncError):
            cds.parse_tool_result([{"type": "text", "text": '{"verdict": "deny"}'}])


if __name__ == "__main__":
    unittest.main()

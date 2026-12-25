#!/usr/bin/env python3
"""Local stdio MCP server that proxies the Claude Docs connector and documents it.

    claude mcp add claude-docs-proxy -- python3 /path/to/claude_docs_mcp.py [--log-dir DIR]

Every message from the client is forwarded to Claude Docs. Every HTTP request
this makes is recorded in DIR (default: claude-docs-api/ beside this file):

    requests.jsonl   one line per request: URL, headers, body, reply, timing.
                     Holds document text. Credentials are removed.
    API.md           reference generated from that log: field names and types
                     only, plus the tools' own descriptions. No document text.
    edits.jsonl      one line per successful edit: which app and session made
                     it, and the doc version it produced. No document text.

Two tools are added to the connector's own, both from claude_docs_sync.py:
list_docs and sync_to_markdown.
Login: see claude_docs_sync.py. Only messages the client starts are proxied;
there is no channel for ones the server would start.
"""
import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_docs_sync as cds  # noqa: E402

SECRET_HEADERS = {"authorization", "cookie", "set-cookie", "proxy-authorization"}
SECRET_KEY = re.compile(r"token|secret|password|authorization|cookie|signature|credential", re.I)
SECRET_IN_URL = re.compile(
    r"([?&][^=&\s\"]*(?:_t|token|sig|signature|credential|key)=)[^&\s\"\\#]+", re.I)
SECRET_IN_TEXT = re.compile(  # the same keys, in JSON that is itself inside a string
    r'("[^"\\]*(?:token|secret|password|authorization|cookie|signature|credential)[^"\\]*"\s*:\s*)'
    r'"(?:[^"\\]|\\.)*"', re.I)
ID_KEY = re.compile(r"^(?=.*\d)[0-9A-Za-z_-]*[0-9a-f]{4,}(-[0-9a-f]{4,})+$|^\d+$")
MAX_STRING = 2000
LIST_TOOL = {
    "name": "list_docs",
    "description": "Local tool: list the Claude Docs this account can see (title, id, link), most "
                   "recently viewed first. Use it to find a doc's id when you have only its name.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Only titles containing this text"},
            "scope": {"type": "string", "enum": ["all", "mine", "shared"], "default": "all"}}},
    "annotations": {"readOnlyHint": True},
}
SYNC_TOOL = {
    "name": "sync_to_markdown",
    "description": "Local tool: save every tab of a Claude Doc as a Markdown file in a folder on "
                   "this computer, rewriting only tabs that changed since the last sync. One-way; "
                   "files edited locally are kept as a .local-<time> copy before being replaced.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "doc": {"type": "string", "description": "Claude Doc link, id or title"},
            "out_dir": {"type": "string", "description": "Absolute path of the folder to write to"}},
        "required": ["doc", "out_dir"]},
}

EDIT_TOOLS = {"create", "update", "delete", "batch"}
SESSION_URI = {
    "type": "string",
    "description": "Link to the conversation or session making this edit, e.g. "
                   "https://claude.ai/code/session_... or https://gemini.google.com/app/... "
                   "Set it whenever you know the real link; never guess one. Kept in a log on the "
                   "user's computer, not in the doc."}


# ---- recording -------------------------------------------------------------

def scrub(value, key=""):
    """Copy for the log: secrets removed, long strings shortened."""
    if isinstance(value, dict):
        return {k: scrub(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, key) for v in value]
    if isinstance(value, str):
        if SECRET_KEY.search(key):
            return "<removed>"
        value = SECRET_IN_URL.sub(r"\1<removed>", value)
        value = SECRET_IN_TEXT.sub(r'\1"<removed>"', value)
        if len(value) > MAX_STRING:
            return f"{value[:MAX_STRING]}… <{len(value)} characters in all>"
    return value


def shape(value):
    """Structure without content: every scalar becomes the name of its type."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            k = "<id>" if ID_KEY.match(k) else k
            out[k] = merge(out[k], shape(v)) if k in out else shape(v)
        return out
    if isinstance(value, list):
        out = []
        for v in value:
            out = merge(out, [shape(v)])
        return out
    return {str: "string", bool: "boolean", int: "number", float: "number"}.get(type(value), "null")


def merge(a, b):
    if a == b:
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: merge(a[k], b[k]) if k in a and k in b else a.get(k, b.get(k))
                for k in [*a, *(k for k in b if k not in a)]}
    if isinstance(a, list) and isinstance(b, list):
        if not a or not b:
            return a or b
        return [merge(a[0], b[0])]
    parts = []
    for x in (a, b):
        for p in x.split(" | ") if isinstance(x, str) else [json.dumps(x)]:
            if p not in parts:
                parts.append(p)
    return " | ".join(parts)


def reply_shape(messages):
    """Shape of a reply, opening up tool results (JSON inside a text block)."""
    out = None
    for msg in messages:
        s = shape(msg)
        result = msg.get("result") if isinstance(msg, dict) else None
        content = result.get("content") if isinstance(result, dict) else None
        if isinstance(content, list):
            for block in content:
                text = block.get("text") if isinstance(block, dict) else None
                if isinstance(text, str) and text.lstrip().startswith("{"):
                    try:
                        inner, _ = json.JSONDecoder().raw_decode(text.lstrip())
                    except ValueError:
                        continue
                    s["(JSON in result.content[].text)"] = shape(inner)
        out = s if out is None else merge(out, s)
    return out


class Recorder:
    def __init__(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        self.log, self.doc = folder / "requests.jsonl", folder / "API.md"
        self.edits = folder / "edits.jsonl"
        self.lock = threading.Lock()
        self.offset, self.groups, self.tools = 0, {}, {}

    @staticmethod
    def append(path, entry):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)

    def add(self, entry):
        with self.lock:
            self.append(self.log, entry)
            self.refresh()

    def add_edit(self, entry):
        with self.lock:
            self.append(self.edits, entry)

    def refresh(self):
        """Read what was appended, by this process or another, and rewrite API.md."""
        with open(self.log, "rb") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                try:
                    self.absorb(json.loads(line))
                except (ValueError, KeyError):
                    continue
        tmp = self.doc.with_name(f".API.{os.getpid()}.tmp")
        tmp.write_text(self.render(), encoding="utf-8")
        os.replace(tmp, self.doc)

    def absorb(self, e):
        g = self.groups.setdefault(e["group"], {
            "http": f"{e['method']} {re.sub(r'mcpsrv_[A-Za-z0-9]+', '{server_id}', e['url'])}",
            "n": 0, "status": {}, "ms": 0, "headers": {}, "request": None, "reply": None})
        g["n"] += 1
        g["ms"] += e["ms"]
        g["status"][str(e["status"])] = g["status"].get(str(e["status"]), 0) + 1
        g["headers"] = e["request_headers"]
        for k in ("request", "reply"):
            new = e["shapes"][k]
            if new is not None:
                g[k] = new if g[k] is None else merge(g[k], new)
        for t in e.get("tools") or []:
            self.tools[t["name"]] = t

    def render(self):
        def block(v):
            return "```json\n" + json.dumps(v, indent=2, ensure_ascii=False) + "\n```\n"
        out = ["# Claude Docs connector: observed API\n",
               "Generated by `claude_docs_mcp.py` from requests it has made. It covers only what "
               "has been seen so far. Values are replaced by their types; fields seen in any call "
               "are merged, so not all appear together. This use of the API isn't documented by "
               "Anthropic and may change.\n",
               "## Requests seen\n", "| Request | Calls | Status | Average time |", "|---|---|---|---|"]
        for name, g in sorted(self.groups.items()):
            status = ", ".join(f"{k} ×{v}" for k, v in sorted(g["status"].items()))
            out.append(f"| {name} | {g['n']} | {status} | {g['ms'] // g['n']} ms |")
        for name, g in sorted(self.groups.items()):
            out += [f"\n## {name}\n", f"`{g['http']}`\n", "Headers:\n", block(g["headers"])]
            if g["request"] is not None:
                out += ["Request body:\n", block(g["request"])]
            if g["reply"] is not None:
                out += ["Reply:\n", block(g["reply"])]
        if self.tools:
            out.append("\n## Tools the connector offers\n")
            for name, t in sorted(self.tools.items()):
                out += [f"### {name}\n", (t.get("description") or "") + "\n", block(t.get("inputSchema"))]
        return "\n".join(out)


RECORDER = None


def recorded_http(url, headers, body=None):
    """Replacement for claude_docs_sync.http: same contract, and records the exchange."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers)
    start, status, reply_headers, text, failure = time.time(), 0, {}, "", None
    try:
        with cds.OPENER.open(req, timeout=120) as r:
            status, reply_headers, text = r.status, r.headers, r.read().decode()
    except urllib.error.HTTPError as e:
        status, reply_headers = e.code, e.headers
        text = e.read().decode("utf-8", "replace")
        failure = (cds.AuthError if status in (401, 403) else cds.SyncError)(
            f"HTTP {status}: {text[:500]}")
        failure.status = status
    except OSError as e:
        failure = cds.SyncError(f"network: {e}")
    ms = int((time.time() - start) * 1000)
    try:
        record(url, headers, body, status, reply_headers, text, failure, start, ms)
    except Exception as e:  # recording must never break the proxied call
        cds.log(f"could not record a request: {type(e).__name__}: {e}")
    if failure:
        raise failure
    return reply_headers, text


def record(url, headers, body, status, reply_headers, text, failure, start, ms):
    try:
        messages = cds.parse_messages(reply_headers.get("Content-Type", ""), text) if text else []
    except ValueError:
        messages = []
    group = "List artifacts" if url.startswith(cds.ARTIFACTS_URL) else "List connectors"
    if body is not None:
        group = body.get("method") or "reply to the server"
        if group == "tools/call":
            group += f" {body['params'].get('name')}"
    tools = None
    if group == "tools/list":
        tools = [t for m in messages for t in m.get("result", {}).get("tools", [])]

    def clean(h):
        return {k: "<removed>" if k.lower() in SECRET_HEADERS else v for k, v in h.items()}
    RECORDER.add({
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)), "ms": ms, "group": group,
        "method": "GET" if body is None else "POST", "url": scrub(url), "status": status,
        "error": str(failure)[:500] if failure else None,
        "request_headers": clean(headers), "request": scrub(body),
        "reply_headers": clean(dict(reply_headers.items())),
        "reply": scrub(messages) if messages else scrub(text),
        "shapes": {"request": None if body is None else shape(body),
                   "reply": reply_shape(messages)},
        "tools": tools})


def record_edit(msg, session_uri, client, replies):
    """Log who made an edit, by the doc version it produced. Refusals and replays are skipped."""
    params = msg["params"]
    args, meta = params.get("arguments") or {}, params.get("_meta") or {}
    result = next((r["result"] for r in replies if isinstance(r.get("result"), dict)), {})
    ack = {}
    for block in result.get("content") or []:
        text = block.get("text") or ""
        if '{"verdict"' in text:
            ack, _ = json.JSONDecoder().raw_decode(text[text.index('{"verdict"'):])
            break
    if result.get("isError") or ack.get("verdict") != "allow" or ack.get("replayed"):
        return
    target = (result.get("_meta") or {}).get("anthropic/docsTarget") or {}
    client = meta.get("io.modelcontextprotocol/clientInfo") or client or {}
    RECORDER.add_edit({
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "app": client.get("name"),
        "session_uri": session_uri, "conversation_id": meta.get("antigravity.google/conversation_id"),
        "tool": params["name"], "docs": target.get("docs") or [(args.get("container") or {}).get("id")],
        "ref": args.get("ref"), "rev": ack.get("rev")})


# ---- proxying --------------------------------------------------------------

class Upstream:
    def __init__(self):
        self.lock = threading.RLock()
        self.url = self.session = self.protocol = self.init = None
        self.client_session = str(uuid.uuid4())

    def post(self, message, retry=True):
        token = cds.get_token()
        with self.lock:
            if self.url is None:
                self.url = cds.find_docs_server(token)
            session = self.session
            headers = {
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "claude-docs-mcp/0.1",
                "X-Mcp-Client-Session-Id": self.client_session}
            if self.protocol:
                headers["MCP-Protocol-Version"] = self.protocol
            if session:
                headers["Mcp-Session-Id"] = session
        try:
            reply_headers, text = cds.http(self.url, headers, message)
        except cds.SyncError as e:
            # 404 with a session id means the session ended: start another, once.
            if retry and session and getattr(e, "status", 0) == 404:
                with self.lock:
                    if self.session == session:
                        self.session = None
                        self.initialize({**self.init, "id": str(uuid.uuid4())})
                        self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, False)
                return self.post(message, False)
            raise
        if reply_headers.get("Mcp-Session-Id"):
            self.session = reply_headers["Mcp-Session-Id"]
        return cds.parse_messages(reply_headers.get("Content-Type", ""), text) if text.strip() else []

    def initialize(self, message):
        self.init, self.protocol, self.session = message, None, None
        replies = self.post(message, False)
        for r in replies:
            self.protocol = r.get("result", {}).get("protocolVersion", self.protocol)
        return replies


def sync_to_markdown(args):
    out = Path(args["out_dir"]).expanduser()
    if not out.is_absolute():
        raise cds.SyncError("out_dir must be an absolute path")
    token = cds.get_token()
    doc = cds.resolve_doc(token, args["doc"])
    out.mkdir(parents=True, exist_ok=True)
    state = cds.load_state(out, doc)
    n = cds.sync(cds.Docs(token), doc, out, state)
    names = sorted(v["file"] for v in state.values() if isinstance(v, dict))
    return f"{n} file(s) changed in {out}. Tabs: " + ", ".join(names)


def list_docs(args):
    docs = cds.list_docs(cds.get_token(), args.get("query") or "", args.get("scope") or "all")
    return json.dumps({"count": len(docs), "docs": docs}, ensure_ascii=False, indent=1)


LOCAL_TOOLS = {"list_docs": (LIST_TOOL, list_docs),
               "sync_to_markdown": (SYNC_TOOL, sync_to_markdown)}


class Server:
    def __init__(self, stdout):
        self.up, self.stdout, self.out_lock = Upstream(), stdout, threading.Lock()
        self.sync_lock = threading.Lock()

    def send(self, message):
        with self.out_lock:
            self.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.stdout.flush()

    def handle(self, msg):
        method, mid = msg.get("method"), msg.get("id")
        try:
            if method == "tools/call" and msg["params"].get("name") in LOCAL_TOOLS:
                try:
                    run = LOCAL_TOOLS[msg["params"]["name"]][1]
                    with self.sync_lock:
                        text, bad = run(msg["params"].get("arguments") or {}), False
                except (cds.SyncError, OSError, KeyError, ValueError, SystemExit) as e:
                    text, bad = f"{type(e).__name__}: {e}", True
                self.send({"jsonrpc": "2.0", "id": mid, "result": {
                    "resultType": "complete",  # required by the 2026-07-28 protocol, ignored before it
                    "content": [{"type": "text", "text": text}], "isError": bad}})
                return
            edit, session_uri = method == "tools/call" and msg["params"].get("name") in EDIT_TOOLS, None
            if edit:  # ours, not the connector's: it refuses arguments it doesn't know
                session_uri = (msg["params"].get("arguments") or {}).pop("session_uri", None)
            replies = self.up.initialize(msg) if method == "initialize" else self.up.post(msg)
            if edit:
                try:
                    record_edit(msg, session_uri, (self.up.init or {}).get("params", {}).get("clientInfo"),
                                replies)
                except Exception as e:  # the edit has landed: never report it as failed
                    cds.log(f"could not record an edit: {type(e).__name__}: {e}")
            answered = False
            for r in replies:
                result = r.get("result")
                if method == "tools/list" and isinstance(result, dict) and "tools" in result:
                    for t in result["tools"]:
                        if t["name"] in EDIT_TOOLS:
                            t["inputSchema"].setdefault("properties", {})["session_uri"] = SESSION_URI
                    if not result.get("nextCursor"):
                        result["tools"] += [t for t, _ in LOCAL_TOOLS.values()]
                answered = answered or (mid is not None and r.get("id") == mid)
                self.send(r)
            if mid is not None and method and not answered:
                raise cds.SyncError("Claude Docs sent no reply to this request")
        except Exception as e:
            cds.log(f"{method}: {type(e).__name__}: {e}")
            if mid is not None and method:
                self.send({"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32000, "message": f"claude-docs-proxy: {type(e).__name__}: {e}"}})

    def run(self, stdin):
        with ThreadPoolExecutor(8) as pool:
            for line in stdin:
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError
                except ValueError:
                    self.send({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "not a JSON-RPC message"}})
                    continue
                # The handshake and notifications keep their order; calls may overlap.
                if msg.get("method") == "initialize" or "id" not in msg:
                    self.handle(msg)
                else:
                    pool.submit(self.handle, msg)


def main():
    global RECORDER
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--log-dir", type=Path,
                    default=Path(__file__).resolve().parent / "claude-docs-api")
    args = ap.parse_args()
    RECORDER = Recorder(args.log_dir)
    cds.http = recorded_http
    Server(sys.stdout).run(sys.stdin)


if __name__ == "__main__":
    main()

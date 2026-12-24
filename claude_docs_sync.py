#!/usr/bin/env python3
"""One-way sync: Claude Doc -> one Markdown file per tab.

    python3 claude_docs_sync.py --list [TITLE_PART]
    python3 claude_docs_sync.py DOC OUT_DIR [--interval 10] [--once]

DOC is a link, an id or a title.

Polls the claude.ai Docs connector over MCP (not a documented use of it). Each poll asks every
tab for its revision, and exports only the tabs whose revision changed.

Auth: Claude Code's own claude.ai login, re-read from the Keychain on every
poll. This script never refreshes it (that could sign Claude Code out), never
prints it, and sends it only to api.anthropic.com and mcp-proxy.anthropic.com. When it expires, polling
pauses until Claude Code next refreshes it.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

# The Docs server (DOCS_URL) refuses this login directly with a 401. Claude Code
# looks up the connector's id and goes through a proxy instead; so do we.
DOCS_URL = "https://api.anthropic.com/v1/pages/mcp"
SERVERS_URL = "https://api.anthropic.com/v1/mcp_servers?limit=1000"
ARTIFACTS_URL = "https://api.anthropic.com/api/frame/artifacts"
PROXY_URL = "https://mcp-proxy.anthropic.com/v1/mcp/{id}"
KEYCHAIN_SERVICE = "Claude Code-credentials"
STATE_NAME = ".claude-docs-sync.json"
BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class SyncError(Exception):
    pass


class AuthError(SyncError):
    pass


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, file=sys.stderr, flush=True)


def get_token():
    p = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
        capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise AuthError("no Claude Code login readable in the Keychain")
    try:
        oauth = json.loads(p.stdout)["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth.get("expiresAt")
    except (ValueError, KeyError, TypeError):
        raise AuthError("Claude Code's Keychain entry has an unexpected shape") from None
    if expires and expires / 1000 < time.time():
        raise AuthError("Claude Code's token has expired; use Claude Code once to refresh it")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib would forward the bearer token to the new host


OPENER = urllib.request.build_opener(NoRedirect)


def http(url, headers, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with OPENER.open(req, timeout=60) as r:
            return r.headers, r.read().decode()
    except urllib.error.HTTPError as e:
        detail = e.read(500).decode("utf-8", "replace")
        kind = AuthError if e.code in (401, 403) else SyncError
        raise kind(f"HTTP {e.code}: {detail}") from None
    except OSError as e:
        raise SyncError(f"network: {e}") from None


def find_docs_server(token):
    _, text = http(SERVERS_URL, {
        "Authorization": f"Bearer {token}",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "oauth-2025-04-20,mcp-servers-2025-12-04",
        "User-Agent": "claude-docs-sync/0.1"})
    for server in json.loads(text)["data"]:
        if server.get("url") == DOCS_URL:
            return PROXY_URL.format(id=server["id"])
    raise SyncError("this account has no Claude Docs connector")


class Docs:
    """Minimal MCP streamable-HTTP client."""

    def __init__(self, token):
        self.headers = {
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "claude-docs-sync/0.1",
            "X-Mcp-Client-Session-Id": str(uuid.uuid4()),  # the proxy requires one
        }
        self.id = 0
        self.url = find_docs_server(token)
        init = self.rpc("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "claude-docs-sync", "version": "0.1"}})
        self.headers["MCP-Protocol-Version"] = init.get("protocolVersion", "2025-06-18")
        http(self.url, self.headers, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    def rpc(self, method, params):
        self.id += 1
        headers, text = http(
            self.url, self.headers, {"jsonrpc": "2.0", "id": self.id, "method": method, "params": params})
        if headers.get("Mcp-Session-Id"):
            self.headers["Mcp-Session-Id"] = headers["Mcp-Session-Id"]
        for msg in parse_messages(headers.get("Content-Type", ""), text):
            if msg.get("id") == self.id:
                if "error" in msg:
                    raise SyncError(f"{method}: {msg['error']}")
                return msg["result"]
        raise SyncError(f"{method}: no reply in the response")

    def tool(self, name, args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        return parse_tool_result(result.get("content", []), name)


def parse_messages(content_type, text):
    if "text/event-stream" not in content_type:
        return [json.loads(text)]
    out = []
    for event in re.split(r"\r?\n\r?\n", text):
        data = [l[5:].lstrip() for l in event.splitlines() if l.startswith("data:")]
        if data:
            out.append(json.loads("\n".join(data)))
    return out


def parse_tool_result(blocks, name="tool"):
    """Find the {"verdict": ...} JSON; prose notices may surround it."""
    for block in blocks:
        text = block.get("text", "").lstrip()
        if not text.startswith("{"):
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(text)
        except ValueError:
            continue
        if "verdict" in obj:
            if obj["verdict"] != "allow":
                raise SyncError(f"{name} refused: {json.dumps(obj)[:400]}")
            return obj
    raise SyncError(f"{name}: unexpected reply: {json.dumps(blocks)[:400]}")


def doc_id(value):
    """The id in a Doc link, short id or UUID; None if value is something else."""
    tail = value.strip().split("#")[0].split("?")[0].rstrip("/").split("/")[-1]
    m = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", tail)
    if m:
        return m.group()
    short = tail.split("-")[-1]
    if " " in tail or not re.fullmatch(f"[{BASE58}]{{16,22}}", short):
        return None
    n = 0
    for c in short:
        n = n * 58 + BASE58.index(c)
    h = f"{n:032x}"
    return "-".join((h[:8], h[8:12], h[12:16], h[16:20], h[20:])) if len(h) == 32 else None


def list_docs(token, query="", scope="all"):
    """Claude Docs this login can see, most recently viewed first."""
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "X-Frame-CP": "go",  # without it the route answers 404
        "Accept": "application/json",
        "User-Agent": "claude-docs-sync/0.1"}
    params = {"rel": scope, "kind": "page,document", "sort": "last_viewed", "limit": 100}
    docs, pages = {}, 0
    while True:
        _, text = http(f"{ARTIFACTS_URL}?{urllib.parse.urlencode(params)}", headers)
        page = json.loads(text)
        for a in page["artifacts"]:
            title = a.get("title") or "Untitled"
            if a.get("type_title") == "Docs" and query.lower() in title.lower():
                docs[a["id"]] = {
                    "title": title, "id": a["id"], "url": f"https://claude.ai/artifact/{a['id']}",
                    "owned_by": "me" if a.get("rel") == "mine" else "someone else",
                    "last_viewed_at": a.get("last_viewed_at")}
        pages += 1
        cursor = page.get("next_page_token")
        if not cursor or cursor == params.get("page_token"):
            return list(docs.values())
        if pages == 100:
            raise SyncError("too many artifacts to list")
        params["page_token"] = cursor


def resolve_doc(token, value):
    """A Doc's id from its link, id or title (whole title, or a part only one Doc has)."""
    found = doc_id(value)
    if found:
        return found
    if not value.strip() or "://" in value:
        raise SyncError(f"not a Claude Doc link, id or title: {value!r}")
    docs = list_docs(token, value.strip())
    exact = [d for d in docs if d["title"].lower() == value.strip().lower()]
    docs = exact or docs
    if len(docs) == 1:
        return docs[0]["id"]
    if not docs:
        raise SyncError(f"no Doc has a title containing {value!r}")
    raise SyncError(f"{len(docs)} Docs match {value!r}: "
                    + "; ".join(f"{d['title']} ({d['id']})" for d in docs[:10]))


def file_names(tabs):
    """tab id -> file name, adding the id where two names would collide."""
    clean = {t["id"]: re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", t["name"]).strip(" .") or "Untitled"
             for t in tabs}
    seen = [n.lower() for n in clean.values()]
    return {i: f"{n} [{i}].md" if seen.count(n.lower()) > 1 else f"{n}.md"
            for i, n in clean.items()}


def write_atomic(path, data):
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def keep_local_edits(path, known_sha):
    """Never destroy a file we did not write, or one edited since we wrote it."""
    if path.exists() and digest(path.read_bytes()) != known_sha:
        backup = path.with_name(f"{path.stem}.local-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
        os.replace(path, backup)
        log(f"kept local changes as {backup.name}")


def sync(docs, doc, out, state):
    container = {"kind": "project", "id": doc}
    files = docs.tool("read", {"ref": {"object": "project", "id": doc}})["files"]
    tabs = [f for f in files if f.get("content", {}).get("engine") == "prose"]
    names = file_names(tabs)
    changed = 0
    for tab in tabs:
        tid, path = tab["id"], out / names[tab["id"]]
        old = state.get(tid, {})
        if old.get("file") == path.name and path.exists():
            rev = docs.tool("read", {
                "ref": {"object": "node", "id": tab["content"]["id"]}, "engine": "prose",
                "container": container,
                "payload": {"kind": "view", "sinceRev": old["rev"]}})["rev"]
            if rev == old["rev"]:
                continue
        result = docs.tool("export", {"container": container, "file": tid, "format": "markdown"})
        data = base64.b64decode(result["data"]["bytes_b64"], validate=True)
        if len(data) != result["data"]["bytes"]:
            raise SyncError(f"{tab['name']}: export was cut short")
        sha = digest(data)
        if not (path.exists() and digest(path.read_bytes()) == sha):
            keep_local_edits(path, old.get("sha") if old.get("file") == path.name else None)
            write_atomic(path, data)
            log(f"wrote {path.name} (rev {result['rev']}, {len(data)} bytes)")
            changed += 1
        previous = old.get("file")
        state[tid] = {"file": path.name, "rev": result["rev"], "sha": sha}
        if previous and previous != path.name and previous not in names.values():
            stale = out / previous
            if stale.exists() and digest(stale.read_bytes()) == old.get("sha"):
                stale.unlink()  # tab renamed; its content now lives in the new file
        write_atomic(out / STATE_NAME, json.dumps(state, indent=1).encode())
    return changed


def load_state(out, doc):
    path = out / STATE_NAME
    state = json.loads(path.read_text()) if path.exists() else {}
    if state and state.get("doc") != doc:
        raise SystemExit(f"{out} already syncs a different doc")
    state["doc"] = doc
    return state


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("doc", nargs="?", default="", help="Claude Doc link, id or title")
    ap.add_argument("out", type=Path, nargs="?")
    ap.add_argument("--list", action="store_true", help="list your Docs and exit")
    ap.add_argument("--interval", type=float, default=10, help="seconds between polls")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    try:
        if args.list:
            for d in list_docs(get_token(), args.doc):
                print(f"{d['id']}  {d['title']}")
            return
        if not args.doc or not args.out:
            ap.error("give a Doc and a folder, or --list")
        doc = resolve_doc(get_token(), args.doc)
    except SyncError as e:
        raise SystemExit(f"error: {e}")
    args.out.mkdir(parents=True, exist_ok=True)
    saved = load_state(args.out, doc)
    docs = token = last_error = None
    failures = 0
    while True:
        try:
            current = get_token()
            if docs is None or current != token:
                docs, token = Docs(current), current
            n = sync(docs, doc, args.out, saved)
            if last_error:
                log("recovered")
            if args.once:
                log(f"done, {n} file(s) changed")
                return
            failures, last_error = 0, None
        except (SyncError, KeyError, ValueError, subprocess.TimeoutExpired) as e:
            if args.once:
                raise SystemExit(f"error: {type(e).__name__}: {e}")
            if str(e) != last_error:
                log(f"{type(e).__name__}: {e} (retrying)")
            docs, last_error = None, str(e)
            failures += 1
        time.sleep(min(args.interval * 2 ** min(failures, 5), 300) if failures else args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

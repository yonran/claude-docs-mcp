# claude-docs-mcp

Tools for Claude Docs, the documents on claude.ai, and a gateway that puts several local MCP servers
behind one. macOS only: the Claude login is read from the Keychain. The two `claude_docs_*.py`
scripts need only Python 3; `gateway.py` runs with [uv](https://docs.astral.sh/uv/).

> Unofficial. This relies on undocumented Anthropic routes that can change without notice.

## MCP server

`claude_docs_mcp.py` is a local stdio MCP server. It forwards everything to the claude.ai Claude Docs
connector, **including edits and deletes**, and records what it sends.

```sh
claude mcp add --scope user claude-docs-proxy -- python3 ~/repos/claude-docs-mcp/claude_docs_mcp.py
```

It adds two tools to the connector's own:

- `list_docs`: the Docs you can see, with ids and links
- `sync_to_markdown`: save a Doc's tabs as Markdown files

It writes to `claude-docs-api/` (change it with `--log-dir`), which git ignores:

- `API.md`: a reference generated from observed traffic, with field names and types but no document text
- `requests.jsonl`: every request and reply. Credentials are removed, but it **contains document text**,
  and it grows without limit
- `edits.jsonl`: one line per successful edit made through this server: app, session link, doc and version
  (`rev`, which `read` accepts as `atRev`). No document text

Docs itself has no field for this, so the proxy adds an optional `session_uri` argument to the edit tools and
removes it before forwarding. The app's model fills it in, so it can be missing or wrong. `agy` also sends its
conversation id, which is logged as `conversation_id`.

## Continuous sync

`claude_docs_sync.py` polls a Doc and rewrites a Markdown file whenever its tab changes.

```sh
python3 claude_docs_sync.py --list [TITLE_PART]
python3 claude_docs_sync.py "Doc title, link or id" OUT_DIR [--interval 10] [--once]
```

Sync is one-way. A file you edited locally is kept as `NAME.local-TIME.md` before it is replaced.
Use one folder per Doc.

## Gateway to several local servers

For Gemini web I run [agentgateway](https://github.com/agentgateway/agentgateway) instead, set up in
`home-manager-config/mcp-gateway.nix` in the yondesktop repo. `gateway.py` is the earlier version; it
can also hide login codes in tool results, which agentgateway can't do without a separate service.

`gateway.py` combines the servers in `gateway.toml` (start from `gateway.example.toml`). Only the
tools listed there are shown or callable, named `SERVER_TOOL`. Resources and prompts are not exposed.

```sh
uv run gateway.py          # stdio, for apps on this computer
uv run gateway.py --http   # http://127.0.0.1:8765/mcp, for a Cloudflare Tunnel
```

`--http` won't start without `hostname` and `[cloudflare_access]`. Every request must carry a
`Cf-Access-Jwt-Assertion` signed by your Access team, for your application, unexpired, and for a
listed email. In Cloudflare:

1. Create a tunnel whose public hostname points to `http://127.0.0.1:8765`.
2. Protect the **whole hostname** with an Access application that allows only your email. Copy its
   AUD tag to `audience`.
3. Turn on Managed OAuth. Allow only your client's redirect URI; leave localhost and loopback off.

`hide_login_codes` replaces numbers that look like one-time codes. It is a pattern match that will
miss some, such as codes with letters. Anyone can text you, so treat message text as untrusted: don't
list tools that send messages or change documents for a web client.

## How it connects

1. Read Claude Code's OAuth token from the Keychain. It is never refreshed, printed or stored; when
   it expires, use Claude Code once to renew it.
2. `GET https://api.anthropic.com/v1/mcp_servers` to find the Claude Docs connector's id. Needs
   `anthropic-beta: mcp-servers-2025-12-04`.
3. `POST https://mcp-proxy.anthropic.com/v1/mcp/{id}` for MCP calls. Needs `X-Mcp-Client-Session-Id`.
   The connector's own address, `https://api.anthropic.com/v1/pages/mcp`, refuses this token.
4. `GET https://api.anthropic.com/api/frame/artifacts` to list Docs. Answers 404 without `X-Frame-CP: go`.

The token is sent only to those two hosts.

## Tests

```sh
uv run python -m unittest discover tests
```

They run offline against fake servers. Without uv, the gateway's tests are skipped.

# claude-docs-mcp

Two standard-library Python 3 scripts for Claude Docs, the documents on claude.ai. macOS only: the
login is read from the Keychain.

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

## Continuous sync

`claude_docs_sync.py` polls a Doc and rewrites a Markdown file whenever its tab changes.

```sh
python3 claude_docs_sync.py --list [TITLE_PART]
python3 claude_docs_sync.py "Doc title, link or id" OUT_DIR [--interval 10] [--once]
```

Sync is one-way. A file you edited locally is kept as `NAME.local-TIME.md` before it is replaced.
Use one folder per Doc.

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
python3 -m unittest discover tests
```

They run offline against a fake server.

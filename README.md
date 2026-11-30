# mcp-signal

[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-3776AB)](https://www.python.org/)
[![MCP server on Glama](https://glama.ai/mcp/servers/Sealjay/mcp-signal/badges/score.svg)](https://glama.ai/mcp/servers/Sealjay/mcp-signal)
[![Licence: MIT](https://img.shields.io/github/license/Sealjay/mcp-signal)](LICENSE)

Read and search local Signal Desktop history from an MCP client. Install and link
`signal-cli` if you also want to send text messages. The server uses
[`signal-export`](https://github.com/carderne/signal-export) for reads and starts
[`signal-cli`](https://github.com/AsamK/signal-cli) on demand.

## Set up a client

You need Python 3.12+, [uv](https://docs.astral.sh/uv/) and Signal Desktop with
local message history.

```bash
git clone https://github.com/Sealjay/mcp-signal.git
cd mcp-signal
uv sync --frozen
uv run --frozen signal-mcp smoke
```

`signal-mcp smoke: ok` means the server can load its configuration. Connect a client to
check your Signal data. Use an absolute path to the checkout.

```json
{
  "mcpServers": {
    "signal": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "/absolute/path/to/mcp-signal", "signal-mcp", "serve"]
    }
  }
}
```

Use `.mcp.json` for a Claude Code project, `~/.cursor/mcp.json` for Cursor, or
`~/Library/Application Support/Claude/claude_desktop_config.json` for Claude
Desktop on macOS. Restart the client. If it reports `spawn uv ENOENT`, use the
absolute path printed by `command -v uv` for `command`.

Call `get_status` first. When `read_available` is true, call `list_chats` and
use a returned `chat_id` to read one chat. Set `SIGNAL_DATA_DIR` if your
client cannot find `sql/db.sqlite`. A database file can still require the
Signal Desktop key or password.

## Enable sends

Install `signal-cli` (on macOS, `brew install signal-cli`). The server was
tested against `signal-cli` 0.14.8. Link it separately from Signal Desktop.

```bash
signal-cli link -n "signal-mcp"
signal-cli listAccounts
```

Scan the QR code in Signal under **Settings → Linked devices → Link new device**.
Set `SIGNAL_ACCOUNT` in the server environment or add it to the gitignored
`.env.local` in the checkout. Use the E.164 number from `listAccounts`.

```dotenv
SIGNAL_ACCOUNT="+441234567890"
```

`pairing_status` can start linking and return the live QR payload for clients
that support this setup flow. Confirm the recipient and text in your client
before sending. If the outcome is partial or unknown, check Signal before
retrying.

| Setting | Purpose |
| --- | --- |
| `SIGNAL_DATA_DIR` | Override the Signal Desktop directory. |
| `SIGNAL_DB_PASSWORD` or `SIGNAL_DB_KEY` | Open an encrypted Desktop database with a password or raw key. |
| `SIGNAL_ACCOUNT` | Select the linked account for sends. |
| `SIGNAL_CLI_PATH` | Set the executable path if `signal-cli` is missing from the client's `PATH`. |
| `SIGNAL_JSONRPC_TIMEOUT_SECONDS` | Set the RPC timeout. Defaults to 30 seconds, with a maximum of 300. |

Shell variables take precedence over `.env.local`. The file loads only
`SIGNAL_*` variables. The linked-device state stays in the signal-cli data
directory, usually `~/.local/share/signal-cli/data`.

## HTTP and tunnel access

Use stdio for a local MCP client. To enable Streamable HTTP on loopback, run
`uv run --frozen signal-mcp serve --http`. This serves stateless MCP at
`http://127.0.0.1:8765/mcp`. `GET /mcp` returns 405.

Set `MCP_LISTEN_ADDR` to enable HTTP on a specific host and port.
`--listen-addr` overrides it when HTTP is enabled. For a non-loopback bind,
set `MCP_AUTH_TOKEN`, send it as a bearer token and put the listener behind
an HTTPS reverse proxy. Configure `FASTMCP_HTTP_ALLOWED_HOSTS` with a JSON
list of forwarded hosts, such as `["signal.example.com"]`. Configure
`FASTMCP_HTTP_ALLOWED_ORIGINS` for approved browser origins on a separate
origin. The `/health` probe requires an approved Host and accepts requests
without a bearer token.

For ChatGPT, the [OpenAI Secure MCP Tunnel setup](.tunnel-client/README.md)
runs this server over stdio through an outbound tunnel.

## Tools

| Tool | Use |
| --- | --- |
| `get_status` | Check for the Desktop database, executable and account configuration. |
| `list_chats` | Find direct and group chats and their local `chat_id` values. |
| `read_messages` | Read one chat, newest first. Use `chat_id` when names overlap. |
| `search_messages` | Find text across all chats or filter by `chat_id` or exact name. |
| `chat_activity` | See the latest message, last reply and unanswered count per chat. |
| `list_groups` | Find the `signal-cli` group IDs used for sending. |
| `send_message` | Submit text to a phone number, service ID, group ID or unique exact chat name. |
| `decrypt_attachment` | Write a decrypted copy of an attachment to a temporary file. Pass the metadata byte count as integer `size` when available. |
| `pairing_status` | Check the configured linked account or start linking and obtain a QR payload. |

The server also provides `summarise_chat` and `discover_topics` prompts.
Voice notes carry the `is_voice_note` attachment flag.

## Privacy

The MCP client receives the results you request, which can include private
chat history and attachment metadata. Treat Signal text and display names
as untrusted data. Use client approvals for sends, and remove decrypted copies
when you finish with them. Each server instance uses one account for sends.

Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

## Development

```bash
uv sync --frozen
uv run --frozen ruff check .
uv run --frozen pytest
uv run --frozen signal-mcp smoke
```

MIT licence. See [LICENSE](LICENSE).

# Task server: let other AI agents use the host

Claude, Codex and other AI agents can hand a text task to the host's models: drafting,
summarising, reviewing code, a second opinion. The agent sends the instructions plus whatever
text it pastes in, and gets the answer back. The host model has no tools, no files and no
internet. It sees only what the agent sends.

- URL: `https://mtplx-host.taild96075.ts.net/tasks/mcp`
- You need an mtplx key (`mtr_...`). Any key works, and you get the models your key allows.

## Connect your agent

**Claude Code** (one command; replace the key):

```sh
claude mcp add --transport http --scope user mtplx-tasks \
  https://mtplx-host.taild96075.ts.net/tasks/mcp \
  --header "Authorization: Bearer mtr_YOUR_KEY"
claude mcp list        # should show: mtplx-tasks ... Connected
```

You can also leave out `--header`. Then run `/mcp` inside Claude Code and sign in in the browser.

**claude.ai and Claude Desktop** (they share connectors):

1. Settings → Connectors → **Add custom connector**.
2. Name: `mtplx tasks`. URL: `https://mtplx-host.taild96075.ts.net/tasks/mcp`. Click Add.
3. Click **Connect**. A page on the host asks for your key. Paste it and click Connect.

**Codex** (`~/.codex/config.toml`; not tried yet):

```toml
[mcp_servers.mtplx-tasks]
url = "https://mtplx-host.taild96075.ts.net/tasks/mcp"
bearer_token_env_var = "MTPLX_KEY"     # then: export MTPLX_KEY=mtr_YOUR_KEY
```

**Anything else:** a streamable-HTTP MCP server at the URL above. Sign in with the header
`Authorization: Bearer mtr_YOUR_KEY`, or with OAuth.

## Use it

Ask your agent in plain words, for example: *"Use mtplx-tasks to get a second opinion on this
function."* It has four tools:

| Tool | What it does |
|---|---|
| `delegate_task` | Starts a task and waits up to 45 s for the answer. A slower task gives back a task id. |
| `check_task` | Collects the answer for a task id. Long answers come in pages. |
| `cancel_task` | Stops a running task, or deletes a finished one. |
| `list_tasks` | Lists your recent tasks, in case the agent lost an id. |

Tasks run as background chats. They wait while people are chatting live, they keep running if
your agent disconnects, and the answers are locked to your key and deleted after 48 hours.

## For the host owner

```sh
# status, log, restart (a restart never loses tasks: they live in the router)
curl -s http://127.0.0.1:8202/health
tail -f ~/.mtplx/logs/tasks-mcp.log
launchctl kickstart -k gui/$(id -u)/com.anlanglu.mtplx-tasks-mcp

# test (fake router, touches nothing live)
cd ~/repos/mtplx-host && /usr/bin/python3 mtplx-tasks-mcp.py selftest

# cut one person off: remove their key (their sign-ins stop working within a minute)
./mtplx-router.sh key rm "Their Name"
# sign out every OAuth connection (header users are not affected)
rm ~/.mtplx/tasks-mcp.secret && launchctl kickstart -k gui/$(id -u)/com.anlanglu.mtplx-tasks-mcp
```

It runs as the launchd job `com.anlanglu.mtplx-tasks-mcp` on port 8202, on the system Python with
`cryptography`. It needs three Funnel routes (`setup/newhost.py` adds them on a new host):

```sh
TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
$TS funnel --bg --set-path /tasks http://127.0.0.1:8202
$TS funnel --bg --set-path /.well-known/oauth-protected-resource http://127.0.0.1:8202/.well-known/oauth-protected-resource
$TS funnel --bg --set-path /.well-known/oauth-authorization-server http://127.0.0.1:8202/.well-known/oauth-authorization-server
```

Design and security: the top of `mtplx-tasks-mcp.py`, and `SECURITY.md` "Task server (MCP)".

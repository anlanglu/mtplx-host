# Task server: let other AI agents use the host

Claude, Codex and other AI agents can hand a task to an agent that runs on the host's own models.
By default it is a full **OpenCode agent**. It can run shell commands (python, git, curl, pip),
read and write files in its own scratch folder, and fetch and search the web. Then it sends back
its answer and any files it made. If your key has the restricted class, it can also use the host's
**ComfyUI** workflows (image generation and editing, upscaling, video, audio) and send the results
back as files. It works inside a macOS sandbox on the host, so it cannot see your files or anyone
else's. Give it what it needs in the task. The `delegate_task` description tells your AI exactly
which tools the host agent has for your key.

- URL: `https://mtplx-host.taild96075.ts.net/tasks/mcp`
- You need a Local AI key (`mtr_...`). Any key works, and you get the models your key allows.

## Connect your agent

**Claude Code** (one command; replace the key):

```sh
claude mcp add --transport http --scope user local-ai-tasks \
  https://mtplx-host.taild96075.ts.net/tasks/mcp \
  --header "Authorization: Bearer mtr_YOUR_KEY"
claude mcp list        # should show: local-ai-tasks ... Connected
```

You can also leave out `--header`. Then run `/mcp` inside Claude Code and sign in in the browser.

**claude.ai and Claude Desktop** (they share connectors):

1. Settings → Connectors → **Add custom connector**.
2. Name: `Local AI tasks`. URL: `https://mtplx-host.taild96075.ts.net/tasks/mcp`. Click Add.
3. Click **Connect**. A page on the host asks for your key. Paste it and click Connect.

**Codex** (`~/.codex/config.toml`; not tried yet):

```toml
[mcp_servers.local-ai-tasks]
url = "https://mtplx-host.taild96075.ts.net/tasks/mcp"
bearer_token_env_var = "LOCAL_AI_KEY"     # then: export LOCAL_AI_KEY=mtr_YOUR_KEY
```

**Anything else:** a streamable-HTTP MCP server at the URL above. Sign in with the header
`Authorization: Bearer mtr_YOUR_KEY`, or with OAuth.

## Use it

Ask your agent in plain words, for example: *"Use local-ai-tasks to research X and write it up as
a markdown file."* It has five tools:

| Tool | What it does |
|---|---|
| `delegate_task` | Starts a task and waits up to 45 s. A slower task gives back a task id. `mode`: `agent` (the default) or `text` (one quick reply, no tools). `files`: files to put in the agent's folder (20 MB in all). `files_from`: an earlier agent task whose files the new one starts with, for follow-ups. `max_minutes`: time limit (default 20, at most 120). |
| `check_task` | Collects the result, or shows progress: steps, tool calls, and the last thing it did. The answer is the agent's final message. If it also wrote text between its tool calls, the result says so; `include_earlier: true` returns that text too. "took" counts from when the task started, not from when it was queued. |
| `get_task_file` | Fetches a file the agent made. Text comes back as text, images as images. |
| `cancel_task` | Stops a task, or deletes a finished one. |
| `list_tasks` | Lists your recent tasks, in case the agent lost an id. |

Agent tasks run on the same queue as everyone's chats. They keep running if your agent
disconnects, and the result and files are locked to your key and deleted after 48 hours.

**Many tasks at once.** You can hand over as many agent tasks as you like (up to 50 waiting per
key): two run at a time per key, and the rest wait in the host's queue, oldest first, instead of
being refused. A waiting task doesn't start while someone's live chat is waiting for the host, so
a batch of delegated work never slows people's chats down; after 15 minutes of waiting it starts
anyway. `check_task` shows its place in the queue. Its time limit (`max_minutes`) starts when it
starts. These two slots are separate from the two your own Tools chats on the chat page use, so a
batch never blocks those. Text-mode tasks don't queue here: up to 16 run at once per key.

Limits per task: 2 GB of files, 8 GB of memory and 2 GB of internet traffic. The agent can reach websites on ports 80 and 443 only. Web search goes through
OpenCode's free providers (Exa or Parallel; it switches when one is rate limited), so search
queries leave the host. It cannot reach the host's own
services, your network, or the tailnet.

The website's chat page (luckysourdough.com/chat.html) uses the same agent when its
**Tools** switch is on. It calls the task server's JSON API at `/tasks/v1/agent`.

## Connected MCP servers

Anyone with a key can give their agent extra tools, from **any MCP server**. Open the web chat's
**Settings**, then **Add an MCP server**. Each server is locked to your key: nobody else can use it
or see it.

- **Address:** any `https` address on the public internet. The host refuses its own services, your
  home network and the tailnet.
- **Sign-in options:**
  - **Automatic:** the service's own sign-in page, OAuth.
  - **API key or header:** for servers that use a key.
  - **None:** for open servers.
  - **Advanced:** for services that only send you back to `localhost`, like Robinhood, where you
    paste the address you land on; and for a client ID, if a service can't register apps itself.
  - **Robinhood** is a one-tap preset.
- **Access**, per server, changeable any time:
  - **Read-only:** only tools that look things up. Uses the server's own read-only labels, or
    else tool names. Anything else is refused by the host.
  - **Full access:** every tool, including ones that change things. The agent is told to act
    only when your message clearly asks.
  - **Per model** (the "Per model" box under each server): every model your key may use can
    follow the server's default or have its own level: full access, view-only, or **no access**
    (that model's tasks don't get the server at all). The host enforces it when a task starts
    and again on every call, so a change applies to tasks already running. The AI that calls
    `delegate_task` is told which model gets which level.
- **Storage:** the address, keys and sign-in are sealed to your key in `~/.local_ai/connections/`.
  **Remove** deletes them.
- **Who may connect:** the host owner can narrow it in `~/.local_ai/connections.json`
  (`{"allowed_keys": ["*"]}` means everyone). The admin key never can.

## For the host owner

```sh
# status, log, restart (a restart fails running agent tasks; text tasks live in the router)
curl -s http://127.0.0.1:8202/health
tail -f ~/.local_ai/logs/tasks-mcp.log
launchctl kickstart -k gui/$(id -u)/com.anlanglu.local-ai-tasks-mcp

# tests: fake router and fake OpenCode (107 checks); sandbox escapes on this Mac (33 checks)
cd ~/repos/local-ai-host && /usr/bin/python3 local-ai-tasks-mcp.py selftest
/usr/bin/python3 local_ai_agent.py sandbox-check

# cut one person off: remove their key (their sign-ins stop working within a minute)
./local-ai-router.sh key rm "Their Name"
# sign out every OAuth connection (header users are not affected)
rm ~/.local_ai/tasks-mcp.secret && launchctl kickstart -k gui/$(id -u)/com.anlanglu.local-ai-tasks-mcp
```

Run `sandbox-check` after every macOS update and every OpenCode update: it fails loudly if
any way out of the sandbox opens up.

It runs as the launchd job `com.anlanglu.local-ai-tasks-mcp` on port 8202, on the system Python
with `cryptography`. Agent mode also uses OpenCode at `~/.opencode/bin/opencode` and a gateway
on 127.0.0.1:8203 that is never published. While a task runs, its folder is
`/private/tmp/local-ai-agent/<id>`. Sealed results are kept in `~/.local_ai/agent-tasks/`. It needs
three Funnel routes (`setup/newhost.py` adds them, and installs OpenCode, on a new host):

```sh
TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
$TS funnel --bg --set-path /tasks http://127.0.0.1:8202
$TS funnel --bg --set-path /.well-known/oauth-protected-resource http://127.0.0.1:8202/.well-known/oauth-protected-resource
$TS funnel --bg --set-path /.well-known/oauth-authorization-server http://127.0.0.1:8202/.well-known/oauth-authorization-server
```

Design and security: the top of `local-ai-tasks-mcp.py` and `local_ai_agent.py`, and `SECURITY.md`
"Task server (MCP)".

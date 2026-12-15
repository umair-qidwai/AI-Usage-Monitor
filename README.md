# AI Usage Monitor

A small self-hosted dashboard for Codex and Claude Code subscription limits. The
collector needs no browser, desktop, API keys, or model calls. The dashboard is
read-only and shows five-hour and weekly remaining quota when available.

## Run on Linux or Raspberry Pi

Install Python 3.11+ and the providers' CLIs you want to monitor. Then run:

```sh
mkdir -p ~/projects
cd ~/projects
git clone https://github.com/umair-qidwai/AI-Usage-Monitor.git
cd AI-Usage-Monitor
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

Open `http://127.0.0.1:8765/`. For a remote host, use
`ssh -L 8765:127.0.0.1:8765 user@host`, then open the same address locally.
Run the monitor as the same OS user as your CLIs.

### Codex

Sign in with `codex login --device-auth` if needed. The monitor calls the
[Codex App Server](https://developers.openai.com/codex/app-server) to read quota
on startup and every five minutes. It backs off on failures and keeps the last
successful values. `CODEX_CMD` can point to an executable or wrapper if needed.

### Claude Code

Sign in with `claude auth login` if needed. Add this `statusLine` entry to your
existing `~/.claude/settings.json`, replacing `/home/you` with your home path
(and preserving any other settings):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 '/home/you/projects/AI-Usage-Monitor/usage_monitor.py' --claude-statusline"
  }
}
```

This supplies the quota status line in Claude Code. If you already use a custom
status line, pipe its same JSON input to the monitor script too rather than
replacing it. See [Claude Code status line](https://code.claude.com/docs/en/statusline).
Quota appears after the first response in a supported subscription session.
**Claude isn't polled while idle.** The dashboard labels older values as cached.
The monitor never reads Claude credentials, initiates a prompt, or polls a
private Claude endpoint.

## API, background mode, and tests

- `/api/usage` and `/ws` expose normalized snapshots. The dashboard uses HTTP
  if WebSocket is unavailable. `/api/health` keeps its provider status strings
  and adds details under `providers`. Claude's timestamp is when changed quota
  was observed; `cached_windows` flags windows retained from an older snapshot.
- The optional `systemd/ai-usage-monitor.service` is a user unit. Copy it into
  `~/.config/systemd/user/`, adjust the two paths if needed, reload systemd, and
  run `systemctl --user enable --now ai-usage-monitor.service`. Set optional
  variables in `~/.config/ai-usage-monitor/env` (or export them for manual use).
- **Upgrading from the old browser collector?** Stop the installed user unit
  before updating. After updating the Python dependencies, replace the
  installed unit with the new template above (adjust paths and remove any old
  launcher overrides), run `systemctl --user daemon-reload`, then start it. A
  Git pull doesn't replace the installed unit, and the old launcher is gone.
- `AI_USAGE_STATE_DIR` overrides the default `$XDG_STATE_HOME/ai-usage-monitor`
  (fallback `~/.local/state/ai-usage-monitor`). Use the same setting for both
  the dashboard and the Claude status line. Keep the quota snapshots private.
- `PORT` defaults to `8765`. Keep `BIND_HOST` at its default `127.0.0.1` unless
  you control who can reach the server. The app has no authentication or TLS.
- Tests: `.venv/bin/pip install httpx2` then
  `.venv/bin/python -m unittest discover -s tests -v`. Optionally run
  `node --test tests/test_dashboard.cjs`. Tests need no accounts.

Unofficial. Not affiliated with OpenAI or Anthropic. [MIT license](LICENSE).

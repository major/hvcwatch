# hvcwatch

A bot that watches my inbox to find alerts from ThinkOrSwim.

## 🔎 Optional research channel

Set `OPENCODE_URL` (HTTPS origin), `OPENCODE_PASSWORD`, and `RESEARCH_WEBHOOK_URL`
in the process environment. Create the second webhook in a different Discord
channel. Do not add it to `DISCORD_WEBHOOK_URLS`. `OPENCODE_DIRECTORY` defaults
to `/home/major/research-desk` on the server. See `.env.example`.

After at least one immediate alert succeeds, hvcwatch queues one research job
per ticker, timeframe, and alert date in the existing SQLite database. Persist
that database across restarts and run one monitor per database. A background
worker starts up to two OpenCode sessions at a time using the Build agent
(`build`) and explicitly selects the model `opencode-go/deepseek-v4.1-flash`
(`providerID: "opencode-go"`, `id: "deepseek-v4.1-flash"`) when creating the
session. It sends the symbol, timeframe, and date, not the email body or webhook.

The worker prompts the remote `volume-catalyst-attribution` skill and checks
every 20 seconds for the Build agent's final answer. It ignores interim updates,
stops waiting after an hour, and logs timeouts. The skill returns the complete
report as JSON (including 0-3 ranked catalysts), so the worker validates it
directly without an extra `/generate` extraction turn. It renders one compact,
field-free Discord badge with the title's symbol, timeframe, daily move, and
relative volume; the session close, volume, and 20-day average; a bold top
catalyst; up to three ranked catalyst rows with confidence bars; and an optional
follow-through note. HVC qualification notes and source details are not shown,
and the embed never warns when a session is below the 3x threshold. Green means
the session closed up, red means it closed down, and gray means flat.

The worker submits a research prompt at most once. If the acknowledgment is
lost, it polls the saved session rather than risking a second paid investigation.
If submission never reached the server, that job will time out.
It retries other failed requests or invalid reports up to three times. If
validation keeps failing, it logs the failure without posting raw text.
Discord retries reuse the saved validated report. A crash or lost acknowledgment
can still cause duplicate delivery.
Stopping local polling does not cancel work on the server.

Use a mailbox folder restricted to verified alert senders. Each eligible alert
can incur research costs. Restrict the research agents' tools and credentials on
the server, and set spending limits there. Treat generated summaries and
potential catalysts as unverified. The bot disables Discord mentions.

## Logging

Logs go to stderr as JSON lines: one object per line with `timestamp` (UTC), `level`, `logger`, and `message`. Extra fields, such as ticker symbols, are top-level keys, and tracebacks appear under `exception`.

Read them with [hl](https://github.com/pamburus/hl):

```sh
# Running in a container (replace <container-name> with your container's name)
podman logs -f <container-name> 2>&1 | hl -F

# Running locally
uv run hvcwatch 2>&1 | hl
```

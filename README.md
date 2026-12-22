# hvcwatch

A bot that watches my inbox to find alerts from ThinkOrSwim.

## 🔎 Optional context on daily alerts

Set `DAILY_HVC_CONTEXT=true`, `OPENCODE_URL` (HTTPS origin), and
`OPENCODE_PASSWORD` to add research to the original daily Discord alert.
`OPENCODE_DIRECTORY` defaults to `/home/major/research-desk` on the server,
where OpenCode must have the `hvc-catalyst-reader` primary agent available.
Existing queued jobs still need the `volume-catalyst-attribution` skill.
Configure the agent with the
default-deny policy in `src/hvcwatch/research.py`. HVC Watch applies the same
policy to the session and checks that OpenCode accepted it before prompting.

Daily alerts sent to Discord incoming webhooks show **Research pending**
in place of the three market stats. Once a Discord delivery is confirmed, its
research job can start as soon as one of the two OpenCode slots is free.
There is no scheduled evening rerun. The email timestamp is the evidence cutoff,
even if the job starts later. OpenCode looks for potential catalysts with the
news and trading data available by that time, without requiring closing prices.
The worker rejects results with evidence timestamped after the cutoff.
It edits the original Discord message with up to three ranked catalysts and
their confidence scores, or **No supported catalyst found yet** if none qualify.
Source notes stay in SQLite alongside the message and webhook IDs used for edits.
Jobs queued before this change keep their original schedule and report format.
Persist SQLite across restarts and run one monitor per database.
Turning off daily context pauses jobs that have not started OpenCode research.
If the separate research channel is also disabled, the worker stops and
pending messages stay as-is until research is re-enabled. Older versions
without daily context cannot pick up daily context jobs because they use a
separate queue. Before rolling back to a version that only supports
completed-session daily context, disable daily context to keep that version
from picking up alert-time jobs.

The daily mode does not require `RESEARCH_WEBHOOK_URL`. If you also configure
the separate research channel below, newly enriched daily alerts use in-place
edits. Weekly and monthly alerts keep their market stats and can still get
separate research posts.

## 🔎 Optional separate research channel

Set `OPENCODE_URL` (HTTPS origin), `OPENCODE_PASSWORD`, and `RESEARCH_WEBHOOK_URL`
in the process environment. Create the second webhook in a different Discord
channel. Do not add it to `DISCORD_WEBHOOK_URLS`. `OPENCODE_DIRECTORY` defaults
to `/home/major/research-desk` on the server. See `.env.example`.

After at least one immediate alert succeeds, hvcwatch queues one research job
per ticker, timeframe, and alert date in the existing SQLite database. Persist
that database across restarts and run one monitor per database. A background
worker starts up to two OpenCode sessions at a time using `research-director`.
It sends the symbol, timeframe, and date, not the email body or webhook.

The worker checks every 20 seconds for a final answer starting with `HVC_FINAL:`.
It ignores interim updates, stops waiting after an hour, and logs timeouts.
It uses the same session's `/generate` endpoint to extract a JSON report. This
additional generation can incur costs. The worker validates the fields and checks
that each cited HTTPS URL appears in the director's answer. It renders one embed
with confidence, evidence, and up to three potential catalysts when available.
Source links and data gaps are used for validation, not shown as Discord fields.
Green means explained,
yellow means a possible explanation, red means unexplained after completed
checks, and gray means incomplete research.

The worker submits a research prompt at most once. If the acknowledgment is
lost, it polls the saved session rather than risking a second paid investigation.
If submission never reached the server, that job will time out.
It retries other failed requests or invalid reports up to three times. If
extraction keeps failing, it logs the failure without posting raw text.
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

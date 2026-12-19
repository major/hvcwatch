"""🔎 Process durable research jobs independently of mailbox delivery."""

import logging
import re
import sqlite3
import time
from contextlib import closing

import requests
from pydantic import ValidationError

from hvcwatch import config, db
from hvcwatch.daily_context import DailyContext
from hvcwatch.notification import DiscordDeliveryError, edit_alert, webhook_destination
from hvcwatch.report import EXTRACTION_PROMPT, Report, research_embed, validate_report
from hvcwatch.types import DiscordReceipt

logger = logging.getLogger(__name__)
DIRECTOR = "research-director"
SKILL = "volume-catalyst-attribution"
SKILL_AGENT = "hvc-catalyst-reader"
SKILL_MODEL = {"id": "gpt-6.2-sol", "providerID": "openai", "variant": "medium"}
SKILL_PERMISSIONS = [
    {"action": "*", "resource": "*", "effect": "deny"},
    # Code Mode does calculations in its sandbox. Shell, fetch, writes, and
    # delegation remain denied, including calls attempted inside Code Mode.
    *[
        {"action": action, "resource": "*", "effect": "allow"}
        for action in (
            "execute",
            "alpaca_get_calendar",
            "alpaca_get_news",
            "alpaca_get_stock_bars",
            "alpaca_get_stock_trades",
            "robinhood_get_earnings_results",
            "robinhood_get_equity_historicals",
            "exa_web_search_exa",
            "exa_web_search_advanced_exa",
        )
    ],
    *[
        {"action": "skill", "resource": skill, "effect": "allow"}
        for skill in (
            SKILL,
            "alpaca-daily",
            "alpaca-tape",
            "earnings-research",
            "exa-discovery",
            "hvc",
            "hvc-scope",
            "index-events",
            "market-calendar",
            "market-data-crosscheck",
            "robinhood-equities",
            "stock-news",
            "us-market-structure",
        )
    ],
    {
        "action": "read",
        "resource": ".opencode/skills/volume-catalyst-attribution/code-mode.md",
        "effect": "allow",
    },
    {"action": "read", "resource": ".opencode/research-data.md", "effect": "allow"},
]
UNAVAILABLE = "null"
MARKER = "HVC_FINAL:"
POLL_SECONDS = 20
TIMEOUT_SECONDS = 3600
API_ERRORS = (
    requests.RequestException,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


def _api(suffix: str, payload: dict | None = None):
    """Use short, authenticated requests only against the configured server."""
    settings = config.get_settings()
    response = requests.request(
        "GET" if payload is None else "POST",
        settings.opencode_url.rstrip("/") + "/api/session" + suffix,
        json=payload,
        auth=("opencode", settings.opencode_password or ""),
        timeout=90 if suffix.endswith("/generate") else 20,
        allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        raise ValueError("OpenCode request failed")
    return response.json()["data"]


def _reply(messages: list[dict], agent: str) -> str | None:
    """Read the completed reply from the selected agent."""
    if len(messages) < 2 or messages[0].get("type") != "idle":
        return None
    reply = messages[1]
    if (
        messages[0].get("outcome") != "succeeded"
        or reply.get("type") != "assistant"
        or reply.get("agent") != agent
        or reply.get("finish") != "stop"
    ):
        return None
    return "\n".join(
        part["text"] for part in reply["content"] if part["type"] == "text"
    ).strip()


def _final(messages: list[dict]) -> str | None:
    """An idle director turn can be an interim update while specialists work."""
    text = _reply(messages, DIRECTOR)
    if not text:
        return None
    # The director sometimes formats the final marker as a Markdown heading.
    text = re.sub(r"^#{1,6}[ \t]+", "", text)
    if text.startswith(MARKER):
        return text.removeprefix(MARKER).strip() or None
    return None


def _extract(session: str) -> str | None:
    """Format completed research without appending another turn to the session."""
    original = _final(_api(f"/{session}/message"))
    if not original:
        return None
    generated = _api(f"/{session}/generate", {"prompt": EXTRACTION_PROMPT})
    return validate_report(generated["text"], original).model_dump_json()


def _daily_result(session: str, ticker: str, day: str) -> str | None:
    """Read the skill's JSON directly, or mark a terminal invalid reply unavailable."""
    messages = _api(f"/{session}/message")
    if not messages or messages[0].get("type") != "idle":
        return None
    try:
        report = DailyContext.model_validate_json(_reply(messages, SKILL_AGENT) or "")
        if report.symbol == ticker and report.session.isoformat() == day:
            return report.model_dump_json()
    except ValidationError:
        pass
    logger.warning(
        "Invalid daily context ticker=%s date=%s session=%s", ticker, day, session
    )
    return UNAVAILABLE


def _edit_daily_alerts(ticker: str, day: str, summary: str) -> None:
    """Checkpoint each destination so a failed edit never repeats successful edits."""
    context = (
        "Research unavailable"
        if summary == UNAVAILABLE
        else DailyContext.model_validate_json(summary).discord_summary()
    )
    destinations = {
        webhook_destination(url): url
        for url in config.get_settings().get_discord_webhook_urls()
    }
    with closing(db._get_connection()) as conn:
        rows = conn.execute(
            """SELECT webhook_id, thread_id, message_id, embed_json
               FROM daily_context_messages WHERE ticker=? AND alert_date=? AND done=0""",
            (ticker, day),
        ).fetchall()
    retry = False
    for row in rows:
        receipt = DiscordReceipt(*row)
        url = destinations.get((receipt.webhook_id, receipt.thread_id))
        try:
            edited = bool(url) and edit_alert(url, receipt, context)
        except requests.RequestException, DiscordDeliveryError:
            retry = True
            continue
        if not edited:
            logger.warning(
                "Could not edit daily alert ticker=%s message_id=%s",
                ticker,
                receipt.message_id,
            )
        with closing(db._get_connection()) as conn, conn:
            conn.execute(
                """UPDATE daily_context_messages SET done=1
                   WHERE ticker=? AND alert_date=? AND webhook_id=? AND message_id=?""",
                (ticker, day, receipt.webhook_id, receipt.message_id),
            )
    if retry:
        raise DiscordDeliveryError("Daily context has pending Discord edits")


def _deliver(title: str, summary: str) -> None:
    """Render the saved report on every attempt without repeating extraction."""
    embed = research_embed(title, Report.model_validate_json(summary))
    response = requests.post(
        config.get_settings().research_webhook_url or "",
        json={"embeds": [embed], "allowed_mentions": {"parse": []}},
        timeout=15,
        allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        raise ValueError("Discord research delivery failed")


def _save(job_id: int, **changes) -> None:
    """Checkpoint one stage, releasing SQLite before the next network call."""
    columns = ", ".join(f"{key}=?" for key in changes)
    with closing(db._get_connection()) as conn, conn:
        conn.execute(
            f"UPDATE research_jobs SET {columns} WHERE rowid=?",
            (*changes.values(), job_id),
        )


def _start_research(
    key: int, session: str | None, title: str, now: int, daily: bool
) -> None:
    """Create a session if needed and submit the prompt at most once."""
    agent = SKILL_AGENT if daily else DIRECTOR
    if not session:
        options = {
            "agent": agent,
            "location": {"directory": config.get_settings().opencode_directory},
            "title": title,
        }
        if daily:
            options["model"] = SKILL_MODEL
            options["permissions"] = SKILL_PERMISSIONS
        info = _api("", options)
        session = info["id"]
        if info["agent"] != agent or not re.fullmatch(r"ses_\w+", session):
            raise ValueError("Unexpected OpenCode session")
        if daily:
            _check_daily_session(info)
        _save(key, session_id=session)
    elif daily:
        _check_daily_session(_api(f"/{session}"))
    if daily:
        payload = {
            "skills": [{"id": SKILL}],
            "text": (
                f"Use the attached {SKILL} skill to analyze this completed US trading "
                f"session: {title}. Use the run start as the information cutoff and keep "
                "post-close developments separate. Use public market data and read-only "
                "research tools. Do not trade, send messages, or modify files. Return the "
                "skill JSON as exactly one raw object without a code fence or surrounding "
                "prose. If the skill is unavailable, report that instead of substituting "
                "another workflow. Use Code Mode for calculations, and report any "
                "unavailable data sources or tools as gaps."
            ),
        }
    else:
        payload = {
            "text": (
                f"Research this high-volume stock alert: {title}. Use only public sources, "
                "read-only. Do not trade, post messages, or modify files. Compare volume "
                "and price to the baseline, explain likely catalysts with dated source "
                "links, confidence and data gaps. Distinguish facts from hypotheses. "
                "Wait for all specialists. Only your final answer must start with the "
                f"literal prefix {MARKER} followed by the report. Include exact HTTPS "
                "source URLs and identify any checks that could not be completed."
            ),
        }
    # A lost acknowledgment must not submit the same paid research twice.
    _save(key, started=now, due=now + POLL_SECONDS, failures=0)
    try:
        _api(f"/{session}/prompt", payload)
    except API_ERRORS as exc:
        _save(key, due=now + 30, failures=1)
        logger.warning(
            "Research submission uncertain job=%s error=%s", key, type(exc).__name__
        )
        return
    logger.info("Research started job=%s session=%s", key, session)


def _check_daily_session(info: dict) -> None:
    """Fail closed if the server does not acknowledge the research session's policy."""
    if (
        info.get("agent") != SKILL_AGENT
        or info.get("model") != SKILL_MODEL
        or info.get("permissions") != SKILL_PERMISSIONS
    ):
        raise ValueError("Unexpected OpenCode research agent, model, or permissions")


def work_once(now: int) -> None:
    """Advance one due job. Only one worker owns the queue per database."""
    with closing(db._get_connection()) as conn:
        row = conn.execute(
            """WITH jobs AS (
                   SELECT rowid, *, timeframe='daily' AND EXISTS (
                       SELECT 1 FROM daily_context_messages AS message
                       WHERE message.ticker=job.ticker AND message.alert_date=job.alert_date
                   ) AS daily_context FROM research_jobs AS job WHERE due IS NOT NULL
               ), enabled AS (
                   SELECT * FROM jobs WHERE (NOT daily_context AND ?) OR
                       (daily_context AND (? OR started IS NOT NULL OR summary IS NOT NULL))
               )
               SELECT rowid, ticker, timeframe, alert_date, session_id,
                      started, summary, failures, daily_context FROM enabled
               WHERE due <= ? AND (session_id IS NOT NULL OR summary IS NOT NULL OR
                   (SELECT count(*) FROM enabled
                    WHERE session_id IS NOT NULL AND summary IS NULL) < 2)
               ORDER BY due, rowid LIMIT 1""",
            (
                config.get_settings().research_enabled,
                config.get_settings().daily_context_enabled,
                now,
            ),
        ).fetchone()
    if not row:
        return
    key, ticker, timeframe, day, session, started, summary, failures, daily = row
    title = f"{ticker} {timeframe} HVC | {day}"
    try:
        if summary:
            if daily:
                _edit_daily_alerts(ticker, day, summary)
                _save(key, due=None)
            else:
                _deliver(title, summary)
                _save(key, due=None, summary=None)
            logger.info("Research delivered job=%s session=%s", key, session)
        elif started is not None:
            if now - started >= TIMEOUT_SECONDS:
                if daily:
                    _save(key, due=now, summary=UNAVAILABLE, failures=0)
                else:
                    _save(key, due=None)
                logger.warning("Research timed out job=%s session=%s", key, session)
                return
            result = _daily_result(session, ticker, day) if daily else _extract(session)
            _save(
                key,
                summary=result,
                due=now if result else now + POLL_SECONDS,
                failures=0,
            )
        else:
            _start_research(key, session, title, now, daily)
    except (*API_ERRORS, DiscordDeliveryError) as exc:
        # Exception messages may contain webhook tokens. Never log URLs.
        retry = now + 30 * 2**failures if failures < 3 else None
        if retry is None and daily and summary is None:
            _save(key, due=now, summary=UNAVAILABLE, failures=0)
        else:
            _save(key, due=retry, failures=failures + 1)
        logger.warning(
            "Research error job=%s error=%s retry_at=%s", key, type(exc).__name__, retry
        )


def run_worker() -> None:
    """Keep slow research and service outages off the IMAP thread."""
    while True:
        try:
            work_once(int(time.time()))
        except sqlite3.Error as exc:
            logger.error("Research worker error type=%s", type(exc).__name__)
        time.sleep(2)

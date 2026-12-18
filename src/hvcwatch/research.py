"""🔎 Process durable research jobs independently of mailbox delivery."""

import logging
import re
import sqlite3
import time
from contextlib import closing

import requests

from hvcwatch import config, db
from hvcwatch.report import Report, research_embed, validate_report

logger = logging.getLogger(__name__)
AGENT = "build"
MODEL = {"id": "deepseek-v4.1-flash", "providerID": "opencode-go"}
SKILL = "volume-catalyst-attribution"
POLL_SECONDS = 20
TIMEOUT_SECONDS = 3600


def _api(suffix: str, payload: dict | None = None):
    """Use short, authenticated requests only against the configured server."""
    settings = config.get_settings()
    response = requests.request(
        "GET" if payload is None else "POST",
        settings.opencode_url.rstrip("/") + "/api/session" + suffix,
        json=payload,
        auth=("opencode", settings.opencode_password or ""),
        timeout=20,
        allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        raise ValueError("OpenCode request failed")
    return response.json()["data"]


def _final(messages: list[dict]) -> str | None:
    """Wait for the Build agent's stopped final answer."""
    if len(messages) < 2 or messages[0].get("type") != "idle":
        return None
    reply = messages[1]
    if (
        messages[0].get("outcome") != "succeeded"
        or reply.get("type") != "assistant"
        or reply.get("agent") != AGENT
        or reply.get("finish") != "stop"
    ):
        return None
    return (
        "\n".join(
            part["text"] for part in reply["content"] if part["type"] == "text"
        ).strip()
        or None
    )


def _extract(session: str) -> str | None:
    """Parse the skill's JSON directly without another generation turn."""
    text = _final(_api(f"/{session}/message"))
    return validate_report(text).model_dump_json() if text else None


def _deliver(ticker: str, timeframe: str, summary: str) -> None:
    """Render the saved report on every attempt without repeating extraction."""
    embed = research_embed(ticker, timeframe, Report.model_validate_json(summary))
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


def work_once(now: int) -> None:
    """Advance one due job. Only one worker owns the queue per database."""
    with closing(db._get_connection()) as conn:
        row = conn.execute(
            """SELECT rowid, ticker, timeframe, alert_date, session_id,
                      started, summary, failures FROM research_jobs
               WHERE due <= ? AND (session_id IS NOT NULL OR
                   (SELECT count(*) FROM research_jobs
                    WHERE session_id IS NOT NULL AND due IS NOT NULL AND summary IS NULL) < 2)
               ORDER BY due, rowid LIMIT 1""",
            (now,),
        ).fetchone()
    if not row:
        return
    key, ticker, timeframe, day, session, started, summary, failures = row
    title = f"{ticker} {timeframe} HVC | {day}"
    try:
        if summary:
            _deliver(ticker, timeframe, summary)
            _save(key, due=None, summary=None)
            logger.info("Research delivered job=%s session=%s", key, session)
        elif started is not None:
            if now - started >= TIMEOUT_SECONDS:
                _save(key, due=None)
                logger.warning("Research timed out job=%s session=%s", key, session)
                return
            result = _extract(session)
            _save(
                key,
                summary=result,
                due=now if result else now + POLL_SECONDS,
                failures=0,
            )
        else:
            if not session:
                info = _api(
                    "",
                    {
                        "agent": AGENT,
                        "model": MODEL,
                        "location": {
                            "directory": config.get_settings().opencode_directory
                        },
                        "title": title,
                    },
                )
                session = info["id"]
                if info["agent"] != AGENT or not re.fullmatch(r"ses_\w+", session):
                    raise ValueError("Unexpected OpenCode session")
                _save(key, session_id=session)
            prompt = (
                f"Use the {SKILL} skill to attribute the high-volume session (HVC) "
                f"for {ticker} on {day} (the completed US trading session yesterday). "
                "Follow the skill's workflow and load any referenced skills it requires. "
                "Work read-only and use dated public/dataset sources. When finished, "
                "return only the pretty-printed valid JSON object in the skill's exact "
                "output schema, with no Markdown code fences or extra commentary."
            )
            # A lost acknowledgment must not submit the same paid research twice.
            failures = 0
            _save(key, started=now, due=now + POLL_SECONDS, failures=failures)
            _api(f"/{session}/prompt", {"text": prompt})
            logger.info("Research started job=%s session=%s", key, session)
    except (
        requests.RequestException,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        # Exception messages may contain webhook tokens. Never log URLs.
        retry = now + 30 * 2**failures if failures < 3 else None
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

"""SQLite database for HVC alert tracking.

Allows at most one alert per ticker, per timeframe, per calendar day. 📅
Each timeframe is tracked on its own, so a daily alert never blocks a weekly
one. It also stores the IMAP position for each folder, so mail is processed
once without writing to the server.
"""

import logging
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from hvcwatch import config
from hvcwatch.types import DiscordReceipt, Timeframe

logger = logging.getLogger(__name__)

_JOB_COLUMNS = """
    ticker TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    alert_date TEXT NOT NULL,
    session_id TEXT,
    started INTEGER,
    summary TEXT,
    due INTEGER DEFAULT 0,
    failures INTEGER DEFAULT 0,
    PRIMARY KEY (ticker, timeframe, alert_date)
"""

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS hvc_alerts (
    ticker TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    alert_date DATE NOT NULL,
    PRIMARY KEY (ticker, timeframe, alert_date)
);
CREATE INDEX IF NOT EXISTS idx_ticker_timeframe ON hvc_alerts(ticker, timeframe);
CREATE TABLE IF NOT EXISTS research_jobs ({_JOB_COLUMNS});
CREATE TABLE IF NOT EXISTS daily_context_jobs ({_JOB_COLUMNS});
CREATE TABLE IF NOT EXISTS daily_context_messages (
    ticker TEXT NOT NULL,
    alert_date TEXT NOT NULL,
    webhook_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    embed_json TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ticker, alert_date, webhook_id, message_id)
);
CREATE TABLE IF NOT EXISTS mailbox_cursor (
    folder TEXT PRIMARY KEY,
    uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL
);
"""


def _get_db_path() -> Path:
    """Get database path from settings or default to ~/.hvcwatch/alerts.db.

    An unset or empty HVCWATCH_DB_PATH uses the default. The parent directory
    is created for either path so sqlite can open the file. 📁
    """
    settings = config.get_settings()
    if settings.hvcwatch_db_path:
        db_path = Path(settings.hvcwatch_db_path)
    else:
        db_path = Path.home() / ".hvcwatch" / "alerts.db"

    db_path.parent.mkdir(parents=True, exist_ok=True)
    return db_path


def _get_connection() -> sqlite3.Connection:
    """Get connection and ensure schema exists."""
    db_path = _get_db_path()
    conn = sqlite3.connect(db_path)

    # Ensure schema exists
    conn.executescript(_SCHEMA)
    _ensure_alert_cutoff(conn)

    return conn


def _ensure_alert_cutoff(conn: sqlite3.Connection) -> None:
    """Add the nullable cutoff without reinterpreting existing daily jobs."""
    column = (
        "SELECT 1 FROM pragma_table_info('daily_context_jobs') WHERE name='alert_at'"
    )
    if conn.execute(column).fetchone():
        return
    # The mailbox and worker threads can both open the database at startup.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(column).fetchone():
            conn.execute("ALTER TABLE daily_context_jobs ADD COLUMN alert_at TEXT")


def get_cursor(folder: str) -> tuple[int, int] | None:
    """
    Get the saved IMAP position for a folder.

    Args:
        folder: IMAP folder name (e.g., "Trading/ToS Alerts")

    Returns:
        (uidvalidity, last_uid) if the folder was saved before, otherwise None
    """
    with closing(_get_connection()) as conn:
        row = conn.execute(
            "SELECT uidvalidity, last_uid FROM mailbox_cursor WHERE folder = ?",
            (folder,),
        ).fetchone()

    if row is None:
        return None
    return row[0], row[1]


def save_cursor(folder: str, uidvalidity: int, last_uid: int) -> None:
    """
    Save the IMAP position for a folder, replacing any earlier position.

    Args:
        folder: IMAP folder name (e.g., "Trading/ToS Alerts")
        uidvalidity: The folder's UIDVALIDITY the UIDs belong to
        last_uid: The highest UID already processed
    """
    with closing(_get_connection()) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mailbox_cursor (folder, uidvalidity, last_uid) VALUES (?, ?, ?)",
            (folder, uidvalidity, last_uid),
        )
        conn.commit()


def should_alert(ticker: str, timeframe: Timeframe, alert_date: date) -> bool:
    """
    Check if an alert should be sent for this ticker, timeframe, and day.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")
        timeframe: Alert timeframe ("daily", "weekly", or "monthly")
        alert_date: Date of the incoming alert

    Returns:
        False if an alert with the same ticker, timeframe, and alert_date is
        already recorded, otherwise True

    Logic:
        - Key is (ticker uppercased, timeframe, alert_date)
        - Same rule for every timeframe, with no weekly or monthly windows
    """
    with closing(_get_connection()) as conn:
        row = conn.execute(
            "SELECT 1 FROM hvc_alerts WHERE ticker = ? AND timeframe = ? AND alert_date = ?",
            (ticker.upper(), timeframe, alert_date.isoformat()),
        ).fetchone()

    # 🔁 A row for this exact key means the alert already went out today
    should_send = row is None
    logger.debug(
        "Dedup check ticker=%s timeframe=%s alert_date=%s should_alert=%s",
        ticker,
        timeframe,
        alert_date,
        should_send,
    )
    return should_send


def supports_research(ticker: str) -> bool:
    """Check whether an alert symbol can be sent to OpenCode."""
    return re.fullmatch(r"[A-Z][A-Z0-9]{0,9}", ticker.upper()) is not None


def record_alert(
    ticker: str,
    timeframe: Timeframe,
    alert_date: date,
    *,
    context_receipts: list[DiscordReceipt] | None = None,
    alert_at: datetime | None = None,
) -> None:
    """
    Record that an alert was sent, so the same day is not alerted again.

    Every timeframe is stored, including daily. Recording the same key twice
    keeps one row.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")
        timeframe: Alert timeframe ("daily", "weekly", or "monthly")
        alert_date: Date the alert was sent
        context_receipts: Confirmed Discord messages to update, if any.
        alert_at: Time on the email, used as the research cutoff for daily context.
    """
    key = (ticker.upper(), timeframe, alert_date.isoformat())
    with closing(_get_connection()) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO hvc_alerts (ticker, timeframe, alert_date) VALUES (?, ?, ?)",
            key,
        )
        if context_receipts:
            if alert_at is None or alert_at.utcoffset() is None:
                raise ValueError("Daily context requires a timezone-aware alert time")
            conn.execute(
                """INSERT OR IGNORE INTO daily_context_jobs
                   (ticker, timeframe, alert_date, due, alert_at) VALUES (?, ?, ?, ?, ?)""",
                (*key, int(alert_at.timestamp()), alert_at.isoformat()),
            )
            conn.executemany(
                """INSERT OR IGNORE INTO daily_context_messages
                   (ticker, alert_date, webhook_id, thread_id, message_id, embed_json)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(key[0], key[2], *receipt) for receipt in context_receipts],
            )
        elif (
            context_receipts is None
            and config.get_settings().research_enabled
            and supports_research(ticker)
        ):
            # Queue in the same transaction, never during a network request.
            try:
                conn.execute(
                    """INSERT OR IGNORE INTO research_jobs (ticker, timeframe, alert_date)
                    VALUES (?, ?, ?)""",
                    (ticker.upper(), timeframe, alert_date.isoformat()),
                )
            except sqlite3.Error:
                logger.exception("Could not queue research ticker=%s", ticker)
        conn.commit()
        logger.debug(
            "Recorded alert ticker=%s timeframe=%s alert_date=%s",
            ticker,
            timeframe,
            alert_date,
        )

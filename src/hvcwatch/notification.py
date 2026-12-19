import json
import logging
import random
import re
import time
from typing import Protocol
from urllib.parse import parse_qs, urlsplit, urlunsplit

import requests
from discord_webhook import DiscordEmbed, DiscordWebhook

from hvcwatch import config
from hvcwatch.types import DiscordReceipt, Timeframe
from hvcwatch.utils import (
    MarketStats,
    get_company_name,
    get_market_stats,
    get_ticker_type,
)

logger = logging.getLogger(__name__)

# 🔁 Discord delivery retry policy
MAX_ATTEMPTS = 4
BASE_DELAY_SECONDS = 1.0
BACKOFF_FACTOR = 2
MAX_WAIT_SECONDS = 30.0
JITTER_FRACTION = 0.1
DISCORD_TIMEOUT_SECONDS = 10

# 🎨 Embed color per timeframe, as hex strings for discord_webhook
TIMEFRAME_COLORS = {
    "daily": "03b2f8",  # 🔵
    "weekly": "9b59b6",  # 🟣
    "monthly": "f39c12",  # 🟠
}


class DiscordDeliveryError(Exception):
    """❌ Discord did not accept a webhook message, even after retries."""


def webhook_destination(url: str) -> tuple[str, str] | None:
    """Identify an incoming Discord webhook and its optional thread without its token."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    match = re.fullmatch(r"/api/(?:v\d+/)?webhooks/([0-9]+)/[\w.-]+", parts.path)
    if parts.scheme != "https" or parts.netloc != "discord.com" or not match:
        return None
    thread = parse_qs(parts.query).get("thread_id", [""])[0]
    return (match[1], thread) if not thread or re.fullmatch(r"[0-9]+", thread) else None


def edit_alert(url: str, receipt: DiscordReceipt, context: str) -> bool:
    """Edit the saved embed; return false if Discord permanently rejected the target."""
    parts = urlsplit(url)
    message_url = urlunsplit((
        parts.scheme,
        parts.netloc,
        f"{parts.path}/messages/{receipt.message_id}",
        f"thread_id={receipt.thread_id}" if receipt.thread_id else "",
        "",
    ))
    embed = json.loads(receipt.embed_json)
    # Receipts from the previous layout may still contain the pending field.
    embed.pop("fields", None)
    embed["description"] = context
    response = requests.patch(
        message_url,
        json={"embeds": [embed], "allowed_mentions": {"parse": []}},
        timeout=DISCORD_TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    if response.status_code == 429 or response.status_code >= 500:
        raise DiscordDeliveryError("Discord edit needs a retry")
    return 200 <= response.status_code < 300


def format_price(price: float) -> str:
    """
    💲 Format a share price for an embed field.

    Args:
        price: The share price in dollars.

    Returns:
        `$1,234.56` (2 decimals) at $1 and up, or `$0.1234` (4 decimals) below $1.
    """
    if price >= 1:
        return f"${price:,.2f}"
    return f"${price:.4f}"


def format_volume(value: float) -> str:
    """
    🔢 Format a share volume in compact form.

    Args:
        value: A number of shares.

    Returns:
        `1.3B`, `1.2M`, or `850.3K` (1 decimal). Below 1,000, a whole number.
    """
    for threshold, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= threshold:
            return f"{value / threshold:.1f}{suffix}"
    return f"{value:.0f}"


def format_dollar_volume(value: float) -> str:
    """
    💵 Format a dollar volume in compact form, with a $ prefix.

    Args:
        value: A number of dollars traded.

    Returns:
        The compact volume with a `$` prefix, such as `$57.6M`.
    """
    return f"${format_volume(value)}"


def _market_stat_fields(stats: MarketStats | None) -> list[tuple[str, str]]:
    """
    📊 Embed fields for the market stats that are known, in display order.

    Args:
        stats: The market stats, or None if the lookup failed.

    Returns:
        (name, value) pairs. A None stat gets no field.
    """
    if stats is None:
        return []
    candidates = (
        ("Price", stats.price, format_price),
        ("Vol 20MA", stats.avg_volume, format_volume),
        ("$Vol 20MA", stats.avg_dollar_volume, format_dollar_volume),
    )
    return [(name, fmt(value)) for name, value, fmt in candidates if value is not None]


def _alert_embed(ticker: str, timeframe: Timeframe, with_context: bool) -> DiscordEmbed:
    """Build the compact daily alert or the existing alert with market stats."""
    company_name = get_company_name(ticker)
    color = TIMEFRAME_COLORS[timeframe]
    if with_context:
        title = f"{ticker}: {company_name}" if company_name else ticker
        return DiscordEmbed(title=title, description="Research pending", color=color)

    ticker_type = get_ticker_type(ticker)
    timeframe_label = timeframe.capitalize() + (" 🔥" if timeframe == "monthly" else "")
    description_parts = (
        f"**{ticker}**" if company_name else None,
        ticker_type,
        timeframe_label,
    )
    embed = DiscordEmbed(
        title=company_name or ticker,
        description=" · ".join(part for part in description_parts if part),
        color=color,
    )
    for name, value in _market_stat_fields(get_market_stats(ticker)):
        embed.add_embed_field(name=name, value=value, inline=True)
    return embed


def _with_jitter(delay: float) -> float:
    """
    🎲 Add a small random extra wait, so many bots do not retry in lockstep.

    Args:
        delay: The base wait in seconds.

    Returns:
        The wait plus up to 10% random jitter.
    """
    return delay + random.uniform(0, JITTER_FRACTION * delay)


def _backoff_seconds(attempt: int) -> float:
    """
    📈 Exponential backoff after a failed attempt, capped at 30 seconds.

    Args:
        attempt: The attempt that just failed, counting from 1.

    Returns:
        The base wait before the next attempt (1, 2, 4, ... seconds).
    """
    return min(BASE_DELAY_SECONDS * BACKOFF_FACTOR ** (attempt - 1), MAX_WAIT_SECONDS)


def _retry_after_seconds(response: requests.Response) -> float:
    """
    ⏳ Read how long Discord asked us to wait after a 429 reply.

    Checks the JSON body's `retry_after` first, then the `Retry-After` header.
    The result is capped at 30 seconds, and bad values count as 0.

    Args:
        response: The 429 reply from Discord.

    Returns:
        Seconds to wait, from 0 up to 30.
    """
    try:
        raw = response.json().get("retry_after")
    except ValueError, AttributeError:  # 🧩 Body is not a JSON object
        raw = None
    if raw is None:
        raw = response.headers.get("Retry-After", 0)
    try:
        return min(max(float(raw), 0.0), MAX_WAIT_SECONDS)
    except TypeError, ValueError:  # 🧩 Non-numeric value, so do not wait
        return 0.0


class NotificationProvider(Protocol):
    """
    🎭 Protocol for notification providers.

    Any class that implements a `send()` method accepting ticker and timeframe
    can be used as a notification provider. This enables duck typing
    for notification platforms.
    """

    def send(self, ticker: str, timeframe: Timeframe) -> None:
        """
        📤 Send notification with ticker and timeframe.

        Args:
            ticker: Stock ticker symbol (e.g., "AAPL")
            timeframe: Alert timeframe ("daily", "weekly", or "monthly")
        """
        ...


class DiscordNotifier:
    """
    📢 Discord notification provider.

    Implements the NotificationProvider protocol to send ticker alerts
    to Discord using rich embeds.
    """

    def __init__(self, webhook_url: str) -> None:
        """
        Initialize Discord notifier with webhook URL.

        Args:
            webhook_url: Discord webhook URL for sending notifications
        """
        self.webhook_url = webhook_url

    def send(
        self, ticker: str, timeframe: Timeframe, *, context: bool = False
    ) -> DiscordReceipt | None:
        """
        📤 Send notification to Discord via webhook.

        Args:
            ticker: Stock ticker symbol (e.g., "AAPL")
            timeframe: Alert timeframe ("daily", "weekly", or "monthly")

        Raises:
            DiscordDeliveryError: Discord rejected the message, or every attempt failed.
        """
        logger.info("Sending to Discord ticker=%s timeframe=%s", ticker, timeframe)
        # 🧩 rate_limit_retry=False: the retry loop in _deliver owns 429 handling
        webhook = DiscordWebhook(
            url=self.webhook_url,
            rate_limit_retry=False,
            timeout=DISCORD_TIMEOUT_SECONDS,
        )

        destination = webhook_destination(self.webhook_url) if context else None
        embed = _alert_embed(ticker, timeframe, destination is not None)
        if destination:
            webhook.allowed_mentions = {"parse": []}
        logo_url = f"https://static.stocktitan.net/company-logo/{ticker.lower()}.webp"
        embed.set_thumbnail(url=logo_url)
        # 🖼️ The transparent image is blank, but it forces every embed to full width
        embed.set_image(url=config.get_settings().transparent_png)
        webhook.add_embed(embed)
        if destination:
            response = self._deliver(webhook, destination)
            return self._receipt(response, destination, webhook.embeds[0])
        self._deliver(webhook)
        return None

    def _receipt(
        self, response: requests.Response, destination: tuple[str, str], embed: dict
    ) -> DiscordReceipt | None:
        """Record a confirmed edit target without treating a missing ID as a failed send."""
        try:
            message_id = response.json()["id"]
            if isinstance(message_id, str) and re.fullmatch(r"[0-9]+", message_id):
                return DiscordReceipt(*destination, message_id, json.dumps(embed))
        except ValueError, KeyError, TypeError:
            pass
        logger.warning(
            "Discord accepted alert without an editable message ID webhook_id=%s",
            destination[0],
        )
        return None

    def _deliver(
        self, webhook: DiscordWebhook, destination: tuple[str, str] | None = None
    ) -> requests.Response:
        """
        🔁 POST the webhook, retrying 429, 5xx, and network errors with backoff.

        Uses `api_post_request` instead of `execute`, because `execute` runs
        json.loads on every reply and so fails on Discord's empty 204 body.

        Args:
            webhook: The configured webhook with its embed already added.

        Raises:
            DiscordDeliveryError: A reply other than 4xx-except-429 is not
                retried, or the last of MAX_ATTEMPTS attempts still failed.
        """
        for attempt in range(1, MAX_ATTEMPTS + 1):
            retry_after = 0.0
            try:
                response = (
                    self._confirmed_post(webhook, destination[1])
                    if destination
                    else webhook.api_post_request()
                )
            except (requests.ConnectionError, requests.Timeout) as error:
                reason = f"network error: {str(error).replace(webhook.url.split('?')[0], '[webhook]')}"
            else:
                if response.status_code in (200, 204):
                    logger.info("Discord response status_code=%s", response.status_code)
                    return response
                status = response.status_code
                reason = f"HTTP {status}: {response.text.replace(webhook.url, '[webhook]')[:200]}"
                if (
                    status != 429 and status < 500
                ):  # 🚫 Other 4xx: retrying will not help
                    raise DiscordDeliveryError(reason)
                if status == 429:
                    retry_after = _retry_after_seconds(response)

            if attempt == MAX_ATTEMPTS:
                raise DiscordDeliveryError(
                    f"gave up after {attempt} attempts: {reason}"
                )
            # ⏳ Wait the longer of the backoff and Discord's retry_after, capped
            delay = max(_backoff_seconds(attempt), retry_after)
            logger.warning(
                "Discord attempt %s/%s failed, retrying reason=%s",
                attempt,
                MAX_ATTEMPTS,
                reason,
            )
            time.sleep(min(_with_jitter(delay), MAX_WAIT_SECONDS))
        raise DiscordDeliveryError("Discord delivery did not run")

    def _confirmed_post(
        self, webhook: DiscordWebhook, thread_id: str
    ) -> requests.Response:
        """Ask Discord for the message ID and use the same thread on later edits."""
        parts = urlsplit(webhook.url)
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        params = {"wait": "true"}
        if thread_id:
            params["thread_id"] = thread_id
        return requests.post(
            url,
            params=params,
            json=webhook.json,
            timeout=DISCORD_TIMEOUT_SECONDS,
            allow_redirects=False,
        )


def notify_all_platforms(
    ticker: str,
    timeframe: Timeframe = "daily",
    *,
    context_receipts: list[DiscordReceipt] | None = None,
) -> int:
    """
    🎼 Orchestrate notifications to Discord webhooks.

    Sends ticker alerts to all configured Discord webhook URLs. A failure on
    one URL is logged, and the others still get the alert.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")
        timeframe: Alert timeframe ("daily", "weekly", or "monthly")

    Returns:
        The number of webhooks that accepted the alert. 0 if none are
        configured or all of them failed.
    """
    logger.info("Sending notifications ticker=%s timeframe=%s", ticker, timeframe)

    # Track how many webhooks accepted the alert
    notifications_sent = 0

    discord_webhook_urls = config.get_settings().get_discord_webhook_urls()
    if not discord_webhook_urls:
        logger.warning("No Discord webhooks configured, nothing sent ticker=%s", ticker)
        return 0

    for webhook_url in discord_webhook_urls:
        try:
            discord_notifier = DiscordNotifier(webhook_url=webhook_url)
            if context_receipts is None:
                discord_notifier.send(ticker, timeframe)
            else:
                receipt = discord_notifier.send(ticker, timeframe, context=True)
                if receipt is not None:
                    context_receipts.append(receipt)
            logger.info(
                "Notification sent successfully ticker=%s timeframe=%s platform=%s",
                ticker,
                timeframe,
                "Discord",
            )
            notifications_sent += 1
        except (DiscordDeliveryError, requests.RequestException, ValueError) as exc:
            logger.error(
                "Failed to send notification ticker=%s platform=%s error=%s",
                ticker,
                "Discord",
                str(exc).replace(webhook_url, "[webhook]"),
            )

    # Warn when every configured webhook failed
    if notifications_sent == 0:
        logger.warning(
            "No Discord notification delivered - all %s webhook(s) failed ticker=%s",
            len(discord_webhook_urls),
            ticker,
        )
    return notifications_sent

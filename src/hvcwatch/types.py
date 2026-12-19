"""Shared type definitions for hvcwatch."""

from typing import Literal, NamedTuple

Timeframe = Literal["daily", "weekly", "monthly"]


class DiscordReceipt(NamedTuple):
    """The information needed to edit one alert without saving a webhook token."""

    webhook_id: str
    thread_id: str
    message_id: str
    embed_json: str

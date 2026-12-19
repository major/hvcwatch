"""Validated catalyst reports and their compact Discord presentation."""

import re
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Symbol = Annotated[str, Field(min_length=1, max_length=10, pattern=r"^[A-Z][A-Z0-9]*$")]
SessionDate = Annotated[
    str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", min_length=10, max_length=10)
]
FreeText = Annotated[str, Field(max_length=4000)]
Label = Annotated[str, Field(min_length=1, max_length=300)]
FollowThroughNote = Annotated[str, Field(max_length=2000)]
Evidence = Annotated[str, Field(min_length=1, max_length=1000)]

COLORS = {
    "up": 0x2ECC71,
    "down": 0xE74C3C,
    "flat": 0x95A5A6,
}


class VolumeContext(BaseModel):
    """The session's price and volume baseline, without display warnings."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    close: float
    prior_close: float
    daily_change_pct: float
    open: float
    day_low: float
    day_high: float | None = None
    volume: int = Field(ge=0)
    prior_20_session_avg_volume: float = Field(ge=0)
    relative_volume: float = Field(ge=0)
    hvc_qualified: bool
    note: FreeText


class Catalyst(BaseModel):
    """One ranked, evidence-backed explanation for the volume session."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    rank: int = Field(ge=1, le=3)
    catalyst: Label
    confidence_pct: int = Field(ge=0, le=100)
    detail: FreeText
    evidence: list[Evidence] = Field(max_length=20)


class FollowThrough(BaseModel):
    """Optional notes from sessions after the volume day."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    note: FollowThroughNote


class Report(BaseModel):
    """The volume-catalyst-attribution skill's exact output contract."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    symbol: Symbol
    session: SessionDate
    volume_context: VolumeContext
    catalysts_ranked: list[Catalyst] = Field(max_length=3)
    follow_through_after_volume_day: FollowThrough

    @model_validator(mode="after")
    def check_ranks(self) -> Self:
        """Keep ranked catalysts consecutive so medals and bars match order."""
        ranks = [catalyst.rank for catalyst in self.catalysts_ranked]
        if ranks != list(range(1, len(ranks) + 1)):
            raise ValueError("Rank catalysts consecutively from 1")
        return self


def validate_report(text: str) -> Report:
    """Accept only the skill's complete JSON object, including 0-3 catalysts."""
    return Report.model_validate_json(text)


def _plain(text: str) -> str:
    """Keep formatting and links under the renderer's control."""
    text = re.sub(r"(?i)https?://\S+", "…", " ".join(text.split()))
    return re.sub(r"([\\`*_{}\[\]()<>|~#])", r"\\\1", text)


def _confidence_bar(percent: int) -> str:
    """Fill one block per ten confidence points, rounding down."""
    filled = min(10, max(0, percent // 10))
    return "▰" * filled + "▱" * (10 - filled)


def research_embed(ticker: str, timeframe: str, report: Report) -> dict:
    """Render one field-free badge with the top catalyst and ranked rows."""
    volume = report.volume_context
    direction = (
        "up"
        if volume.daily_change_pct > 0
        else "down"
        if volume.daily_change_pct < 0
        else "flat"
    )
    if report.catalysts_ranked:
        top = report.catalysts_ranked[0]
        lines = [f"**{top.confidence_pct}% — {_plain(top.catalyst)}**", ""]
        medals = ("🥇", "🥈", "🥉")
        lines.extend(
            f"{medals[index]} {catalyst.confidence_pct}% "
            f"{_confidence_bar(catalyst.confidence_pct)} {_plain(catalyst.catalyst)}"
            for index, catalyst in enumerate(report.catalysts_ranked)
        )
    else:
        lines = ["No ranked catalysts identified."]
    follow_note = report.follow_through_after_volume_day.note.strip()
    if follow_note:
        lines.extend(["", f"Follow-through: {_plain(follow_note)}"])
    return {
        "title": f"{ticker} · {timeframe.capitalize()} HVC",
        "color": COLORS[direction],
        "description": "\n".join(lines),
    }

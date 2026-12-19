"""Validate the OpenCode skill's JSON and render a compact Discord field."""

import math
from datetime import date
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from hvcwatch.report import _plain

Price = Annotated[FiniteFloat, Field(gt=0)]
Label = Annotated[str, Field(min_length=1, max_length=120)]
Note = Annotated[str, Field(min_length=1, max_length=6000)]


class SkillResult(BaseModel):
    """Apply the same strict parsing rules throughout the skill contract."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class VolumeContext(SkillResult):
    """The target day's volume and price compared with their baselines."""

    close: Price
    prior_close: Price
    daily_change_pct: FiniteFloat
    open: Price
    day_high: Price
    day_low: Price
    volume: Annotated[int, Field(ge=0, le=2**63 - 1)]
    prior_20_session_avg_volume: Price
    relative_volume: Annotated[FiniteFloat, Field(ge=0)]
    hvc_qualified: bool
    note: Note

    @model_validator(mode="after")
    def check_volume_math(self) -> Self:
        """Check displayed metrics and use the unrounded ratio for qualification."""
        ratio = self.volume / self.prior_20_session_avg_volume
        change = 100 * (self.close / self.prior_close - 1)
        if not math.isclose(ratio, self.relative_volume, abs_tol=0.005):
            raise ValueError("Relative volume does not match the provided baseline")
        if not math.isclose(change, self.daily_change_pct, abs_tol=0.01):
            raise ValueError("Price change does not match the provided closes")
        if self.hvc_qualified != (ratio > 3):
            raise ValueError("HVC qualification does not match the unrounded ratio")
        return self


class Catalyst(SkillResult):
    """One ranked explanation with supporting evidence."""

    rank: Annotated[int, Field(ge=1, le=3)]
    catalyst: Label
    confidence_pct: Annotated[int, Field(ge=0, le=100)]
    detail: Note
    evidence: Annotated[list[Note], Field(min_length=1, max_length=10)]


class FollowThrough(SkillResult):
    """Post-session information kept apart from the catalyst ranking."""

    note: Note


class DailyContext(SkillResult):
    """The symbol, trading session, volume context, and ranked explanations."""

    symbol: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9]{0,9}$")]
    session: date
    volume_context: VolumeContext
    catalysts_ranked: Annotated[list[Catalyst], Field(max_length=3)]
    follow_through_after_volume_day: FollowThrough

    @model_validator(mode="after")
    def check_ranking(self) -> Self:
        """Require consecutive ranks with confidence in descending order."""
        if [item.rank for item in self.catalysts_ranked] != list(
            range(1, len(self.catalysts_ranked) + 1)
        ):
            raise ValueError("Catalyst ranks are out of order")
        scores = [item.confidence_pct for item in self.catalysts_ranked]
        if scores != sorted(scores, reverse=True):
            raise ValueError("Catalyst confidence is out of order")
        return self

    def discord_summary(self) -> str:
        """Show the ranked catalyst lines with their confidence scores."""
        lines = [
            f"{item.rank}. **{item.confidence_pct}%** · {_plain(item.catalyst)}"
            for item in self.catalysts_ranked
        ] or ["No supported catalyst found"]
        if not self.volume_context.hvc_qualified:
            lines.insert(0, "HVC not confirmed")
        return "\n".join(lines)

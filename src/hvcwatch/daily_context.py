"""Validate OpenCode research JSON and render a compact Discord field."""

import math
from datetime import date, datetime
from typing import Annotated, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    model_validator,
)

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


class CatalystDetails(SkillResult):
    """One ranked explanation and its confidence."""

    rank: Annotated[int, Field(ge=1, le=3)]
    catalyst: Label
    confidence_pct: Annotated[int, Field(ge=0, le=100)]
    detail: Note


class Catalyst(CatalystDetails):
    """A completed-session catalyst with source notes."""

    evidence: Annotated[list[Note], Field(min_length=1, max_length=10)]


class AlertEvidence(SkillResult):
    """One source with a verified availability time."""

    source: Note
    available_at: AwareDatetime


class AlertCatalyst(CatalystDetails):
    """An alert-time catalyst with timestamped sources."""

    evidence: Annotated[list[AlertEvidence], Field(min_length=1, max_length=10)]


class FollowThrough(SkillResult):
    """Post-session information kept apart from the catalyst ranking."""

    note: Note


class RankedContext[T: CatalystDetails](SkillResult):
    """Shared validation and rendering for ranked catalysts."""

    symbol: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9]{0,9}$")]
    session: date
    catalysts_ranked: Annotated[list[T], Field(max_length=3)]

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

    def ranked_lines(self) -> list[str]:
        """Show the ranked catalyst lines with their confidence scores."""
        return [
            f"{item.rank}. **{item.confidence_pct}%** · {_plain(item.catalyst)}"
            for item in self.catalysts_ranked
        ]


class AlertContext(RankedContext[AlertCatalyst]):
    """Catalyst research about what was known when the alert fired."""

    def evidence_available_by(self, cutoff: datetime) -> bool:
        """Reject sources that report availability after the original alert."""
        return all(
            source.available_at <= cutoff
            for catalyst in self.catalysts_ranked
            for source in catalyst.evidence
        )

    def discord_summary(self) -> str:
        """Show a preliminary result without inventing a catalyst."""
        return "\n".join(self.ranked_lines()) or "No supported catalyst found yet"


class DailyContext(RankedContext[Catalyst]):
    """The full-session result needed by jobs queued before alert-time research."""

    volume_context: VolumeContext
    follow_through_after_volume_day: FollowThrough

    def discord_summary(self) -> str:
        """Show the legacy volume verdict and ranked catalysts."""
        lines = self.ranked_lines() or ["No supported catalyst found"]
        if not self.volume_context.hvc_qualified:
            lines.insert(0, "HVC not confirmed")
        return "\n".join(lines)

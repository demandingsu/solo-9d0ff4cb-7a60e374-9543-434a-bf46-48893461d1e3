"""Pydantic request/response models and request validation."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_PERIODS = 16
MAX_WINDOWS = 20


class RegisterRequest(BaseModel):
    """Initial registration of one seen dimming and the candidate periods."""

    seen_minute: int = Field(..., description="Minute number of the already seen dimming")
    candidate_periods: list[int] = Field(
        ..., description="Candidate integer-minute periods (1..16 distinct positive values)"
    )

    @field_validator("candidate_periods")
    @classmethod
    def _validate_periods(cls, value: list[int]) -> list[int]:
        if not value:
            raise ValueError("at least one candidate period is required")
        if len(value) > MAX_PERIODS:
            raise ValueError(f"at most {MAX_PERIODS} candidate periods are allowed")
        if any(p <= 0 for p in value):
            raise ValueError("candidate periods must be positive integer minutes")
        if len(set(value)) != len(value):
            raise ValueError("candidate periods must be distinct")
        return value


class SheetRequest(BaseModel):
    """One completed observation sheet."""

    start_minute: int = Field(..., description="Inclusive start minute of the watch")
    end_minute: int = Field(..., description="Exclusive end minute of the watch")
    seen_dimmings: list[int] = Field(
        default_factory=list,
        description="All dimming minutes observed while watching; empty list means none seen",
    )

    @model_validator(mode="after")
    def _validate_sheet(self) -> "SheetRequest":
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute (half-open interval)")
        if len(set(self.seen_dimmings)) != len(self.seen_dimmings):
            raise ValueError("seen_dimmings must not contain duplicate minutes")
        for minute in self.seen_dimmings:
            if not (self.start_minute <= minute < self.end_minute):
                raise ValueError(
                    "every seen dimming must lie within [start_minute, end_minute)"
                )
        self.seen_dimmings.sort()
        return self


class WindowRequest(BaseModel):
    """One available watching window."""

    start_minute: int
    end_minute: int

    @model_validator(mode="after")
    def _validate_window(self) -> "WindowRequest":
        if self.end_minute <= self.start_minute:
            raise ValueError("end_minute must be greater than start_minute (half-open interval)")
        return self


class PlanRequest(BaseModel):
    """Up to 20 pairwise non-overlapping available windows."""

    windows: list[WindowRequest]

    @model_validator(mode="after")
    def _validate_windows(self) -> "PlanRequest":
        if len(self.windows) > MAX_WINDOWS:
            raise ValueError(f"at most {MAX_WINDOWS} windows are allowed")
        ordered = sorted(self.windows, key=lambda w: (w.start_minute, w.end_minute))
        for earlier, later in zip(ordered, ordered[1:]):
            # Half-open intervals: touching at a boundary (earlier.end == later.start)
            # is allowed, any strict overlap is rejected.
            if later.start_minute < earlier.end_minute:
                raise ValueError(
                    "windows must be pairwise non-overlapping (half-open intervals; "
                    "touching at a boundary is allowed)"
                )
        self.windows = ordered
        return self


class SheetResponse(BaseModel):
    id: int
    start_minute: int
    end_minute: int
    seen_dimmings: list[int]


class RegisterResponse(BaseModel):
    seen_minute: int
    candidate_periods: list[int]
    surviving_periods: list[int]
    sheet_count: int


class SheetAcceptedResponse(BaseModel):
    accepted: bool
    sheet_id: int | None
    surviving_periods: list[int]
    eliminated_periods: list[int]
    reason: str | None = None


class CampaignStatusResponse(BaseModel):
    registered: bool
    seen_minute: int | None
    candidate_periods: list[int]
    surviving_periods: list[int]
    sheets: list[SheetResponse]


class PlannedWindowResponse(BaseModel):
    start_minute: int
    end_minute: int
    length_minutes: int
    hit_periods: list[int]
    predicted_dimmings: dict[str, list[int]]


class PlanResponse(BaseModel):
    feasible: bool
    total_watch_minutes: int
    selected_windows: list[PlannedWindowResponse]
    covered_periods: list[int]
    surviving_periods: list[int]
    unhittable_periods: list[int]
    uncovered_periods: list[int]

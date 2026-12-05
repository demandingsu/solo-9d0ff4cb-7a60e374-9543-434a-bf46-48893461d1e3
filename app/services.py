"""Pure domain logic: dimming prediction, period filtering and watch planning.

Timeline convention
--------------------
A registration fixes the first *seen* dimming at integer minute ``seen_minute``.
For a candidate period ``p`` (an integer number of minutes), every later dimming
is predicted at::

    seen_minute + k * p        (k = 0, 1, 2, ...)

i.e. one prediction every period, starting at the seen dimming itself.

An observation sheet covers the half-open interval ``[start, end)``.  A sheet is
consistent with a period exactly when the dimmings predicted inside that
interval are, as a set, precisely the dimmings written on the sheet (a sheet
with no dimming listed is a valid "saw nothing" sheet).  A period is kept only
if it matches *every* sheet.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Sheet:
    """One observation sheet."""

    start: int
    end: int
    dimmings: tuple[int, ...]


@dataclass(frozen=True)
class Window:
    """One available watching window, half-open ``[start, end)``."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start


def predicted_dimmings(seen_minute: int, period: int, start: int, end: int) -> list[int]:
    """All predicted dimmings of ``period`` inside half-open ``[start, end)``.

    The sequence is ``seen_minute + k*period`` for non-negative integers ``k``.
    Minutes before ``seen_minute`` never contain a prediction.
    """
    if period <= 0 or end <= start or end <= seen_minute:
        return []
    # Smallest k >= 0 with seen_minute + k*period >= start.  For positive
    # divisor p, ceil(a/p) = -((-a)//p); this identity also works when a is
    # negative (Python's // floors towards negative infinity).
    first_k = -((seen_minute - start) // period)
    if first_k < 0:
        first_k = 0
    # Largest k with seen_minute + k*period <= end - 1.  The numerator is
    # non-negative because end > seen_minute is guaranteed above.
    last_k = (end - 1 - seen_minute) // period
    if last_k < first_k:
        return []
    return [seen_minute + k * period for k in range(first_k, last_k + 1)]


def sheet_matches_period(seen_minute: int, period: int, sheet: Sheet) -> bool:
    """Return True when the sheet agrees with the period's predictions."""
    predicted = predicted_dimmings(seen_minute, period, sheet.start, sheet.end)
    return predicted == sorted(sheet.dimmings)


def surviving_periods(
    seen_minute: int, candidates: list[int], sheets: list[Sheet]
) -> list[int]:
    """Candidates consistent with every sheet, returned in sorted order."""
    kept = [p for p in candidates if all(sheet_matches_period(seen_minute, p, s) for s in sheets)]
    return sorted(kept)


def window_hits_period(seen_minute: int, period: int, window: Window) -> bool:
    """True when watching the whole window would catch at least one dimming."""
    return bool(predicted_dimmings(seen_minute, period, window.start, window.end))


@dataclass(frozen=True)
class PlanResult:
    """Outcome of planning a night of watching."""

    feasible: bool
    selected_windows: list[Window]
    total_minutes: int
    covered_periods: list[int]
    unhittable_periods: list[int]
    # Reserved for reporting periods that cannot be jointly covered even though
    # each one has a hitting window. With union coverage this case cannot occur,
    # so the field is always empty; kept for API shape stability.
    uncovered_periods: list[int]


def plan_watch(
    seen_minute: int,
    periods: list[int],
    windows: list[Window],
) -> PlanResult:
    """Pick windows hitting every period while minimising total watch minutes.

    The windows are already validated as pairwise non-overlapping half-open
    intervals, so any subset is jointly watchable.  The problem is a weighted
    set cover (weight = window length) solved with bitmask dynamic programming:
    there are at most 16 periods, so 2**16 states and at most 20 windows.

    Ties on total minutes are broken deterministically: fewer windows, then the
    lexicographically smaller tuple of window indices.
    """
    periods = sorted(periods)
    n = len(periods)
    if n == 0:
        return PlanResult(True, [], 0, [], [], [])

    full_mask = (1 << n) - 1

    # Which periods each window hits; windows hitting no remaining period are
    # irrelevant and dropped.
    window_masks: list[tuple[Window, int]] = []
    hit_by_any = 0
    for window in windows:
        mask = 0
        for i, period in enumerate(periods):
            if window_hits_period(seen_minute, period, window):
                mask |= 1 << i
        if mask:
            window_masks.append((window, mask))
            hit_by_any |= mask

    unhittable = [periods[i] for i in range(n) if not (hit_by_any >> i) & 1]
    if unhittable:
        return PlanResult(False, [], 0, [], unhittable, [])

    # Bitmask DP over the set of covered periods.  The cost tuple is
    # (total watch minutes, number of windows, sorted tuple of window indices);
    # comparing it lexicographically gives the primary objective (minimum
    # minutes) and deterministic tie-breaking.
    dp: list[tuple[int, int, tuple[int, ...]] | None] = [None] * (1 << n)
    dp[0] = (0, 0, ())

    for state in range(1 << n):
        current = dp[state]
        if current is None:
            continue
        for w_idx, (window, mask) in enumerate(window_masks):
            new_state = state | mask
            if new_state == state:
                continue
            candidate = (
                current[0] + window.length,
                current[1] + 1,
                tuple(sorted(current[2] + (w_idx,))),
            )
            if dp[new_state] is None or candidate < dp[new_state]:
                dp[new_state] = candidate

    best = dp[full_mask]
    # hit_by_any covers every period, so taking all useful windows is always a
    # feasible cover and best cannot be None here.
    assert best is not None
    chosen_indices = list(best[2])

    selected = [window_masks[i][0] for i in chosen_indices]
    covered = sorted(
        {p for w in selected for p in periods if window_hits_period(seen_minute, p, w)}
    )
    return PlanResult(True, selected, best[0], covered, [], [])

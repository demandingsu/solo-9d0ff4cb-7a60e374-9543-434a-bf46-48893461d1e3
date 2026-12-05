"""FastAPI application for the eclipsing-binary watch planner.

Endpoints
---------
``POST /api/register``  Register the seen dimming and up to 16 candidate periods.
``POST /api/sheets``    Add one observation sheet; refused if it would eliminate
                        every surviving period (old records stay untouched).
``GET  /api/status``    Current campaign, candidates, surviving periods, sheets.
``POST /api/plan``      Plan minimum-total-minute non-overlapping windows that
                        hit every surviving period, or list unhittable periods.

Interactive documentation is served at ``/docs``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from . import database as db
from .models import (
    CampaignStatusResponse,
    PlanRequest,
    PlanResponse,
    PlannedWindowResponse,
    RegisterRequest,
    RegisterResponse,
    SheetAcceptedResponse,
    SheetRequest,
    SheetResponse,
)
from .services import (
    Sheet,
    Window,
    plan_watch,
    predicted_dimmings,
    surviving_periods,
)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="Eclipsing Binary Watch Planner",
    version="1.0.0",
    description=(
        "Register one observed dimming with candidate periods, record "
        "observation sheets, keep only periods consistent with every sheet, "
        "and plan the shortest total watch covering every surviving period."
    ),
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


def _require_campaign(conn) -> tuple[int, list[int]]:
    campaign = db.get_campaign(conn)
    if campaign is None:
        raise HTTPException(status_code=409, detail="no campaign registered yet; call POST /api/register first")
    return campaign["seen_minute"], db.get_candidates(conn)


@app.post("/api/register", response_model=RegisterResponse, status_code=201)
def register_campaign(payload: RegisterRequest) -> RegisterResponse:
    with db.write_lock, db.transaction() as conn:
        if db.get_campaign(conn) is not None:
            raise HTTPException(
                status_code=409,
                detail="a campaign is already registered; registration happens exactly once",
            )
        periods = sorted(payload.candidate_periods)
        db.create_campaign(conn, payload.seen_minute, periods)
        return RegisterResponse(
            seen_minute=payload.seen_minute,
            candidate_periods=periods,
            surviving_periods=periods,
            sheet_count=0,
        )


@app.post("/api/sheets", response_model=SheetAcceptedResponse)
def add_sheet(payload: SheetRequest) -> SheetAcceptedResponse:
    # Serialised so concurrent supplements cannot interleave: each request
    # re-evaluates the surviving set against the committed state and rolls back
    # if its sheet would eliminate every remaining period.
    with db.write_lock, db.transaction() as conn:
        seen_minute, candidates = _require_campaign(conn)
        existing = db.get_sheets(conn)
        before = surviving_periods(seen_minute, candidates, existing)

        new_sheet = Sheet(
            start=payload.start_minute,
            end=payload.end_minute,
            dimmings=tuple(payload.seen_dimmings),
        )
        after = surviving_periods(seen_minute, candidates, existing + [new_sheet])

        if not after:
            # Raising inside the transaction context triggers rollback, so no
            # row from this request is persisted.
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "sheet rejected: it would eliminate every surviving period",
                    "surviving_periods_before": before,
                },
            )

        sheet_id = db.insert_sheet(conn, new_sheet.start, new_sheet.end, list(new_sheet.dimmings))
        eliminated = sorted(set(before) - set(after))
        return SheetAcceptedResponse(
            accepted=True,
            sheet_id=sheet_id,
            surviving_periods=after,
            eliminated_periods=eliminated,
            reason=None,
        )


@app.get("/api/status", response_model=CampaignStatusResponse)
def status() -> CampaignStatusResponse:
    with db.write_lock, db.read_transaction() as conn:
        campaign = db.get_campaign(conn)
        if campaign is None:
            return CampaignStatusResponse(
                registered=False,
                seen_minute=None,
                candidate_periods=[],
                surviving_periods=[],
                sheets=[],
            )
        seen_minute = campaign["seen_minute"]
        candidates = db.get_candidates(conn)
        sheet_rows = conn.execute("SELECT id, start_min, end_min FROM sheet ORDER BY id").fetchall()
        sheet_responses: list[SheetResponse] = []
        sheet_models: list[Sheet] = []
        for row in sheet_rows:
            dim_rows = conn.execute(
                "SELECT minute FROM sheet_dimming WHERE sheet_id = ? ORDER BY minute",
                (row["id"],),
            ).fetchall()
            dimmings = [r["minute"] for r in dim_rows]
            sheet_responses.append(
                SheetResponse(
                    id=row["id"],
                    start_minute=row["start_min"],
                    end_minute=row["end_min"],
                    seen_dimmings=dimmings,
                )
            )
            sheet_models.append(Sheet(start=row["start_min"], end=row["end_min"], dimmings=tuple(dimmings)))
        return CampaignStatusResponse(
            registered=True,
            seen_minute=seen_minute,
            candidate_periods=candidates,
            surviving_periods=surviving_periods(seen_minute, candidates, sheet_models),
            sheets=sheet_responses,
        )


@app.post("/api/plan", response_model=PlanResponse)
def make_plan(payload: PlanRequest) -> PlanResponse:
    with db.write_lock, db.read_transaction() as conn:
        seen_minute, candidates = _require_campaign(conn)
        sheets = db.get_sheets(conn)
        periods = surviving_periods(seen_minute, candidates, sheets)
        if not periods:
            # Unreachable in practice: the sheet endpoint refuses to empty the
            # surviving set. Kept as an explicit, well-formed response.
            return PlanResponse(
                feasible=False,
                total_watch_minutes=0,
                selected_windows=[],
                covered_periods=[],
                surviving_periods=[],
                unhittable_periods=[],
                uncovered_periods=[],
            )

        windows = [Window(start=w.start_minute, end=w.end_minute) for w in payload.windows]
        result = plan_watch(seen_minute, periods, windows)

        selected_responses: list[PlannedWindowResponse] = []
        for window in result.selected_windows:
            hit_periods = [
                p for p in periods if predicted_dimmings(seen_minute, p, window.start, window.end)
            ]
            predictions = {
                str(p): predicted_dimmings(seen_minute, p, window.start, window.end)
                for p in hit_periods
            }
            selected_responses.append(
                PlannedWindowResponse(
                    start_minute=window.start,
                    end_minute=window.end,
                    length_minutes=window.length,
                    hit_periods=hit_periods,
                    predicted_dimmings=predictions,
                )
            )

        return PlanResponse(
            feasible=result.feasible,
            total_watch_minutes=result.total_minutes,
            selected_windows=selected_responses,
            covered_periods=result.covered_periods,
            surviving_periods=periods,
            unhittable_periods=result.unhittable_periods,
            uncovered_periods=result.uncovered_periods,
        )

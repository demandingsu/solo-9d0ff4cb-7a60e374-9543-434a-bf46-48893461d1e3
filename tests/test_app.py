"""Self-tests for the eclipse watch planner.

Run with::

    PYTHONPATH=/tmp/pylibs python3 -m pytest tests/ -v

Each test uses an isolated temporary SQLite file, so the application's real
data volume is never touched.
"""

from __future__ import annotations

import os
import tempfile
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmpdir = tempfile.mkdtemp(prefix="eclipse-test-")
    db_path = os.path.join(tmpdir, "test.db")
    monkeypatch.setenv("DB_PATH", db_path)
    # Import after the env var is set; the database layer resolves DB_PATH on
    # every connection, so no module reload is required.
    from app.database import init_db
    from app.main import app
    from fastapi.testclient import TestClient

    init_db()
    with TestClient(app) as test_client:
        yield test_client


def _register(client, seen_minute=100, periods=(3, 4, 5, 6)):
    response = client.post(
        "/api/register",
        json={"seen_minute": seen_minute, "candidate_periods": list(periods)},
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# Registration and validation
# ---------------------------------------------------------------------------

def test_register_and_status(client):
    body = _register(client)
    assert body["surviving_periods"] == [3, 4, 5, 6]
    assert body["sheet_count"] == 0

    status = client.get("/api/status").json()
    assert status["registered"] is True
    assert status["seen_minute"] == 100
    assert status["candidate_periods"] == [3, 4, 5, 6]
    assert status["surviving_periods"] == [3, 4, 5, 6]
    assert status["sheets"] == []


def test_registration_is_once_only(client):
    _register(client)
    response = client.post(
        "/api/register", json={"seen_minute": 1, "candidate_periods": [2]}
    )
    assert response.status_code == 409
    # Original registration is untouched.
    assert client.get("/api/status").json()["seen_minute"] == 100


def test_register_validation(client):
    too_many = client.post(
        "/api/register",
        json={"seen_minute": 0, "candidate_periods": list(range(1, 18))},
    )
    assert too_many.status_code == 422

    bad_period = client.post(
        "/api/register", json={"seen_minute": 0, "candidate_periods": [1, -2]}
    )
    assert bad_period.status_code == 422

    duplicates = client.post(
        "/api/register", json={"seen_minute": 0, "candidate_periods": [3, 3]}
    )
    assert duplicates.status_code == 422


def test_endpoints_require_registration(client):
    assert client.post("/api/sheets", json={"start_minute": 0, "end_minute": 10}).status_code == 409
    assert client.post("/api/plan", json={"windows": []}).status_code == 409


# ---------------------------------------------------------------------------
# Observation sheets, including the "saw nothing" empty-field case
# ---------------------------------------------------------------------------

def test_empty_field_sheet_filters_periods(client):
    # Seen dimming at minute 100, candidates 3,4,5,6.
    _register(client)

    # Empty-field ("saw nothing") watch [101, 106).  Reference predictions:
    # p=3 -> [103], p=4 -> [104], p=5 -> [105], p=6 -> [] (events 96, 102).
    # Only p=6 is consistent with seeing nothing, so it alone survives.
    response = client.post(
        "/api/sheets", json={"start_minute": 101, "end_minute": 106, "seen_dimmings": []}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] is True
    assert body["surviving_periods"] == [6]
    assert body["eliminated_periods"] == [3, 4, 5]

    status = client.get("/api/status").json()
    assert status["surviving_periods"] == [6]
    assert status["sheets"][0]["seen_dimmings"] == []


def test_sheet_with_dimmings_and_half_open_end(client):
    _register(client, seen_minute=100, periods=(3, 4, 5, 6))

    # [108, 113): reference predictions
    # p=3 -> [109, 112] ; p=4 -> [108, 112] ; p=5 -> [110] ; p=6 -> [112].
    # Recording exactly [112] matches only p=6; every other period predicts
    # extra dimmings that were not reported, so it is eliminated.
    response = client.post(
        "/api/sheets",
        json={"start_minute": 108, "end_minute": 113, "seen_dimmings": [112]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["surviving_periods"] == [6]

    # A contradicting sheet: [110, 113) claims a dimming at 111, but p=6
    # predicts nothing there (events at 108 and 114). It would empty the
    # surviving set, so it is rejected and the old sheet stays untouched.
    rejected = client.post(
        "/api/sheets", json={"start_minute": 110, "end_minute": 113, "seen_dimmings": [111]}
    )
    assert rejected.status_code == 409
    status = client.get("/api/status").json()
    assert len(status["sheets"]) == 1
    assert status["surviving_periods"] == [6]


def test_rejected_sheet_keeps_old_records(client):
    _register(client, seen_minute=100, periods=(3, 6))

    # First empty-field sheet narrows the field to p=6 only.
    ok = client.post(
        "/api/sheets", json={"start_minute": 101, "end_minute": 106, "seen_dimmings": []}
    )
    assert ok.status_code == 200
    assert ok.json()["surviving_periods"] == [6]

    # Same interval now claiming a dimming at 103: p=6 predicts nothing inside
    # [101,106), so the sheet would eliminate p=6 -> rejected.
    rejected = client.post(
        "/api/sheets", json={"start_minute": 101, "end_minute": 106, "seen_dimmings": [103]}
    )
    assert rejected.status_code == 409
    detail = rejected.json()["detail"]
    assert detail["surviving_periods_before"] == [6]

    status = client.get("/api/status").json()
    assert len(status["sheets"]) == 1
    assert status["surviving_periods"] == [6]


def test_sheet_validation(client):
    _register(client)
    bad_interval = client.post(
        "/api/sheets", json={"start_minute": 10, "end_minute": 10, "seen_dimmings": []}
    )
    assert bad_interval.status_code == 422

    out_of_range = client.post(
        "/api/sheets",
        json={"start_minute": 10, "end_minute": 12, "seen_dimmings": [12]},
    )
    assert out_of_range.status_code == 422

    duplicate = client.post(
        "/api/sheets",
        json={"start_minute": 10, "end_minute": 20, "seen_dimmings": [15, 15]},
    )
    assert duplicate.status_code == 422


def test_cumulative_consistency_across_sheets(client):
    _register(client, seen_minute=0, periods=(2, 3, 4))
    # [0,3) recording only [0]: p=2 also predicts 2 (unreported) -> eliminated,
    # p=3 predicts [0], p=4 predicts [0]; survivors {3, 4}.
    r1 = client.post(
        "/api/sheets",
        json={"start_minute": 0, "end_minute": 3, "seen_dimmings": [0]},
    )
    assert r1.json()["surviving_periods"] == [3, 4]
    # [3,6) recording only [3]: p=3 predicts [3], p=4 predicts [4] (unreported)
    # -> p=4 eliminated; only p=3 survives.
    r2 = client.post(
        "/api/sheets",
        json={"start_minute": 3, "end_minute": 6, "seen_dimmings": [3]},
    )
    assert r2.json()["surviving_periods"] == [3]
    assert r2.json()["eliminated_periods"] == [4]


# ---------------------------------------------------------------------------
# Concurrent supplements
# ---------------------------------------------------------------------------

def test_concurrent_supplements_are_serialised_and_safe(client):
    _register(client, seen_minute=100, periods=(3, 6))

    results: list = []
    errors: list = []

    def post(payload):
        try:
            results.append(client.post("/api/sheets", json=payload))
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    # Two identical empty-field sheets: each alone narrows to p=6; repeating
    # the same empty watch stays consistent with p=6, so every request is
    # accepted and at no point may the surviving set become empty.
    payload = {"start_minute": 101, "end_minute": 106, "seen_dimmings": []}
    threads = [threading.Thread(target=post, args=(payload,)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(results) == 6
    assert all(response.status_code == 200 for response in results), [r.text for r in results]
    status = client.get("/api/status").json()
    assert len(status["sheets"]) == 6
    assert status["surviving_periods"] == [6]


def test_concurrent_rejecting_supplements_preserve_state(client):
    _register(client, seen_minute=100, periods=(6,))
    # With a single surviving period, a sheet that claims a dimming the period
    # never predicts always empties the set and must be rejected under
    # concurrency. p=6 predicts nothing inside [101,106) (events 96, 102).
    payload = {"start_minute": 101, "end_minute": 106, "seen_dimmings": [103]}
    responses: list = []
    threads = [
        threading.Thread(target=lambda: responses.append(client.post("/api/sheets", json=payload)))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(response.status_code == 409 for response in responses)
    status = client.get("/api/status").json()
    assert status["sheets"] == []
    assert status["surviving_periods"] == [6]


# ---------------------------------------------------------------------------
# Watch planning
# ---------------------------------------------------------------------------

def test_plan_feasible_minimum_minutes(client):
    _register(client, seen_minute=100, periods=(3, 4, 5, 6))
    # Reference predictions per window:
    # [110,112): only p=5 -> [110]                                  (length 2)
    # [112,116): p=3 -> [112,115], p=4 -> [112], p=5 -> [115],
    #             p=6 -> [112]  -> hits every period               (length 4)
    # [120,121): p=4 -> [120], p=5 -> [120]                        (length 1)
    response = client.post(
        "/api/plan",
        json={
            "windows": [
                {"start_minute": 110, "end_minute": 112},
                {"start_minute": 112, "end_minute": 116},
                {"start_minute": 120, "end_minute": 121},
            ]
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["feasible"] is True
    assert body["covered_periods"] == [3, 4, 5, 6]
    # The middle window alone covers every period with 4 minutes and no
    # combination excluding it can hit p=3 or p=6.
    assert body["total_watch_minutes"] == 4
    assert len(body["selected_windows"]) == 1
    selected = body["selected_windows"][0]
    assert (selected["start_minute"], selected["end_minute"]) == (112, 116)
    assert selected["hit_periods"] == [3, 4, 5, 6]
    assert selected["predicted_dimmings"] == {
        "3": [112, 115],
        "4": [112],
        "5": [115],
        "6": [112],
    }


def test_plan_prefers_shorter_combination(client):
    _register(client, seen_minute=0, periods=(2, 3))
    # [0,1): both periods dim at 0 -> covers both, length 1
    # [2,4): p=2 at 2, p=3 at 3 -> covers both, length 2
    # [6,7): both periods dim at 6 -> covers both, length 1
    response = client.post(
        "/api/plan",
        json={
            "windows": [
                {"start_minute": 0, "end_minute": 1},
                {"start_minute": 2, "end_minute": 4},
                {"start_minute": 6, "end_minute": 7},
            ]
        },
    )
    body = response.json()
    assert body["feasible"] is True
    # Minimum total is 1 minute; the length-2 window is never chosen.  The two
    # length-1 windows tie, and the deterministic tie rule picks the earlier one.
    assert body["total_watch_minutes"] == 1
    assert [(w["start_minute"], w["end_minute"]) for w in body["selected_windows"]] == [(0, 1)]


def test_plan_infeasible_lists_unhittable(client):
    _register(client, seen_minute=100, periods=(3, 6))
    # [200,202): for p=3 the neighbouring events are 199 (k=33) and 202
    # (k=34, excluded by the half-open end); for p=6 they are 196 (k=16) and
    # 202 (k=17, excluded). Neither period has an event in the window, so both
    # are unhittable.
    response = client.post(
        "/api/plan", json={"windows": [{"start_minute": 200, "end_minute": 202}]}
    )
    body = response.json()
    assert response.status_code == 200
    assert body["feasible"] is False
    assert body["selected_windows"] == []
    assert body["unhittable_periods"] == [3, 6]
    assert body["total_watch_minutes"] == 0


def test_plan_partial_coverage_reports_unhittable(client):
    _register(client, seen_minute=0, periods=(2, 7))
    # [2,3): p=2 dims at 2; p=7's events are 0 and 7, none inside -> p=7 has
    # no window that can hit it.
    body = client.post(
        "/api/plan", json={"windows": [{"start_minute": 2, "end_minute": 3}]}
    ).json()
    assert body["feasible"] is False
    assert body["unhittable_periods"] == [7]


def test_plan_combines_windows_when_cheaper(client):
    _register(client, seen_minute=0, periods=(2, 3))
    # [0,3): both periods have events (p=2 at 0,2; p=3 at 0) but costs 3.
    # [3,4): p=3 at 3 only; [4,5): p=2 at 4 only. The two single-period
    # windows together cost 2 and jointly cover both periods, beating the
    # single 3-minute window.
    body = client.post(
        "/api/plan",
        json={
            "windows": [
                {"start_minute": 0, "end_minute": 3},
                {"start_minute": 3, "end_minute": 4},
                {"start_minute": 4, "end_minute": 5},
            ]
        },
    ).json()
    assert body["feasible"] is True
    assert body["total_watch_minutes"] == 2
    assert [(w["start_minute"], w["end_minute"]) for w in body["selected_windows"]] == [
        (3, 4),
        (4, 5),
    ]
    assert body["covered_periods"] == [2, 3]


def test_plan_window_validation(client):
    _register(client)
    overlap = client.post(
        "/api/plan",
        json={
            "windows": [
                {"start_minute": 0, "end_minute": 5},
                {"start_minute": 3, "end_minute": 8},
            ]
        },
    )
    assert overlap.status_code == 422

    touching = client.post(
        "/api/plan",
        json={
            "windows": [
                {"start_minute": 0, "end_minute": 5},
                {"start_minute": 5, "end_minute": 9},
            ]
        },
    )
    assert touching.status_code == 200

    too_many = client.post(
        "/api/plan",
        json={"windows": [{"start_minute": i, "end_minute": i + 1} for i in range(21)]},
    )
    assert too_many.status_code == 422


def test_plan_after_sheets_uses_survivors_only(client):
    _register(client, seen_minute=100, periods=(3, 4, 5, 6))
    # Empty-field sheet leaves only p=6.
    client.post(
        "/api/sheets", json={"start_minute": 101, "end_minute": 106, "seen_dimmings": []}
    )
    # Window [112,114) catches p=6's dimming at 112.
    body = client.post(
        "/api/plan", json={"windows": [{"start_minute": 112, "end_minute": 114}]}
    ).json()
    assert body["feasible"] is True
    assert body["surviving_periods"] == [6]
    assert body["total_watch_minutes"] == 2
    assert body["selected_windows"][0]["hit_periods"] == [6]
    assert body["selected_windows"][0]["predicted_dimmings"] == {"6": [112]}


def test_docs_available(client):
    response = client.get("/docs")
    assert response.status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/").status_code in (200, 307)


if __name__ == "__main__":
    # Allow running without pytest installed: python tests/test_app.py
    raise SystemExit(pytest.main([__file__, "-v"]))

"""Tests for P1.7 research intent: hard constraints, preferences, and exclusions."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from functions.orchestrator.graphs.trip_planner.graph import route_evidence_decision_node


@pytest.mark.asyncio
async def test_p1_7_research_intent_required_dining_optional_hidden_and_explicit_exclusion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Explicit exclusions omit excluded categories; hard_constraints drive required dining & query context."""
    exec_id = str(uuid.uuid4())
    state = {
        "execution_id": exec_id,
        "owner_id": str(uuid.uuid4()),
        "trip_id": str(uuid.uuid4()),
        "brief": {
            "origin_name": "Kolkata",
            "origin_lat": 22.5726,
            "origin_lng": 88.3639,
            "destinations": [
                {"name": "Darjeeling", "latitude": 27.041, "longitude": 88.2663, "stay_days": 2},
                {"name": "Kalimpong", "latitude": 27.0594, "longitude": 88.4695, "stay_days": 1},
            ],
            "start_date": "2026-12-01",
            "end_date": "2026-12-04",
            "traveler_preferences": ["hidden gems"],
            "hard_constraints": ["must have halal dining", "no lodging"],
        },
        "laya_decisions": [],
        "bypass_laya": True,
        "_session_factory": session_factory,
    }
    out = await route_evidence_decision_node(state)  # type: ignore[arg-type]
    by_purpose = {t["payload"]["purpose"]: t["payload"] for t in out["pending_tasks"]}

    # 1. Required dining from hard_constraints, with halal context and <= 4 queries
    assert by_purpose["dining"]["is_required"] is True
    assert len(by_purpose["dining"]["queries"]) <= 4
    assert any("halal" in str(q.get("query", q)).lower() for q in by_purpose["dining"]["queries"])

    # 2. Optional hidden places from traveler_preferences
    assert by_purpose["hidden_places"]["is_required"] is False

    # 3. Explicit exclusion ("no lodging") omits lodging task
    assert "lodging" not in by_purpose

    # 4. Destination coverage preserved on attractions_hours
    assert set(by_purpose["attractions_hours"]["covered_destinations"]) == {"Darjeeling", "Kalimpong"}

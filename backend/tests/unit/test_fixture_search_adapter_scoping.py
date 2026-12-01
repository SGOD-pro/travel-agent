"""Regression tests for purpose- and destination-scoped FixtureSearchAdapter."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from functions.evidence_collector.fixtures import FixtureSearchAdapter, RawObservation


def _build_scoped_adapter() -> FixtureSearchAdapter:
    now = datetime.now(UTC)
    return FixtureSearchAdapter(
        fixtures=[
            RawObservation.create(
                source_url="https://karnatakatourism.org/mysuru-palace",
                publisher="Karnataka Tourism",
                excerpt_text="Mysuru Palace in Mysuru, Karnataka is open daily from 10:00 to 17:30.",
                artifact_ref={
                    "category": "attraction",
                    "query_purpose": "attractions",
                    "destination": "Srirangapatna, Karnataka",
                },
                retrieved_at=now,
            ),
            RawObservation.create(
                source_url="https://karnatakatourism.org/srirangapatna-temple",
                publisher="Karnataka Tourism",
                excerpt_text="Sri Ranganathaswamy Temple in Srirangapatna, Karnataka.",
                artifact_ref={
                    "category": "attraction",
                    "query_purpose": "attractions",
                    "destination": "Srirangapatna, Karnataka",
                },
                retrieved_at=now,
            ),
        ]
    )


@pytest.mark.asyncio
async def test_advisory_first_then_venue_does_not_leak_venues() -> None:
    adapter = _build_scoped_adapter()
    adv = await adapter.search(
        "Srirangapatna, Karnataka road closure advisory",
        extra_params={"query_purpose": "advisory", "destination": "Srirangapatna, Karnataka"},
    )
    assert adv == []

    venues = await adapter.search(
        "Srirangapatna, Karnataka attractions",
        extra_params={"query_purpose": "attractions", "destination": "Srirangapatna, Karnataka"},
    )
    assert len(venues) == 2


@pytest.mark.asyncio
async def test_venue_first_then_advisory_does_not_leak_venues() -> None:
    adapter = _build_scoped_adapter()
    venues = await adapter.search(
        "Srirangapatna, Karnataka attractions",
        extra_params={"query_purpose": "attractions", "destination": "Srirangapatna, Karnataka"},
    )
    assert len(venues) == 2

    adv = await adapter.search(
        "Srirangapatna, Karnataka road closure advisory",
        extra_params={"query_purpose": "advisory", "destination": "Srirangapatna, Karnataka"},
    )
    assert adv == []

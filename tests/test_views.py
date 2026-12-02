"""Focused tests for the read-only view builders in `services.views`."""

from __future__ import annotations

from cygnusloom.content.library import ClockRules
from cygnusloom.services.events import CampaignState
from cygnusloom.services.views import time_view


def test_time_view_is_none_without_a_clock_or_parts() -> None:
    assert time_view(CampaignState(), None) is None
    assert time_view(CampaignState(), ClockRules(parts=(), stale_days=1)) is None

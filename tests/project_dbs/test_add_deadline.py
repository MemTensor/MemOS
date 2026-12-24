"""Both Add deadlines use database seconds and survive handing the job to another process."""

from datetime import datetime, timedelta, timezone

from memos.project_dbs.add_deadline import claim_clock, remaining, resume, suspend
from memos.project_dbs.item import AddStage


def test_preparation_and_entries_account_for_retries_switches_and_staged_gaps():
    clock = resume({}, "prepare", 100)
    assert resume(clock, "prepare", 6100) == clock
    assert remaining(clock, 6100) == 1200
    clock = suspend(clock, 6100)
    clock = resume(clock, "entries", 6100)
    assert remaining(clock, 6100) == 7200
    assert remaining(resume(clock, "entries", 8200), 13299) == 1
    assert remaining(clock, 13300) == 0
    clock = suspend(clock, 7300)
    # Wait in Default Topic for six hours before a Formation reuses both budgets.
    clock = resume(clock, "prepare", 28900)
    assert remaining(clock, 28900) == 1200
    clock = resume(suspend(clock, 29000), "entries", 29000)
    assert remaining(clock, 29000) == 6000


def test_first_s4_claim_charges_ready_queue_but_not_predecessor_wait():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    timing = {
        "enqueued_at": (now - timedelta(hours=5)).isoformat(),
        "predecessor_at": (now - timedelta(minutes=90)).isoformat(),
    }
    active = claim_clock({}, AddStage.ORGANIZE_ENTRIES, timing, now)
    assert remaining(active, now.timestamp()) == 1800
    assert claim_clock(active, AddStage.ORGANIZE_ENTRIES, {}, now) == active
    assert remaining(claim_clock({}, AddStage.EXTRACT, {}, now), now.timestamp()) == 7200

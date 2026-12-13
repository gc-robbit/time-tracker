import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from time_tracker.storage import Storage
from time_tracker.tracker import (
    DEFAULT_WORKDAY,
    InvalidTransitionError,
    Tracker,
)


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs: int) -> None:
        self.current += timedelta(**kwargs)


@pytest.fixture
def clock() -> FakeClock:
    # 2026-10-20 07:00 UTC; tests only assert against locally-converted dates
    return FakeClock(datetime(2026, 10, 20, 7, 0, tzinfo=UTC))


@pytest.fixture
def tracker(tmp_path, clock) -> Tracker:
    storage = Storage(tmp_path / "test.db")
    yield Tracker(storage, now=clock)
    storage.close()


# -- state machine ---------------------------------------------------------


def test_initial_state_is_idle(tracker: Tracker) -> None:
    assert tracker.state() == "idle"
    assert tracker.active_since() is None
    assert tracker.last_event is None


def test_start_moves_to_running(tracker: Tracker, clock: FakeClock) -> None:
    event = tracker.start("web")
    assert tracker.state() == "running"
    assert tracker.active_since() == event.ts == clock.current


def test_start_twice_raises(tracker: Tracker) -> None:
    tracker.start("web")
    with pytest.raises(InvalidTransitionError, match="already running"):
        tracker.start("web")


def test_start_at_backdates_the_session(tracker: Tracker, clock: FakeClock) -> None:
    started = clock.current - timedelta(hours=2)
    event = tracker.start("web", at=started)

    assert event.ts == started
    assert tracker.active_since() == started
    session = tracker.current_session()
    assert session is not None
    assert session.worked == timedelta(hours=2)


def test_start_at_rejects_a_future_time(tracker: Tracker, clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="future"):
        tracker.start("web", at=clock.current + timedelta(minutes=1))


def test_start_at_rejects_a_naive_time(tracker: Tracker, clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        tracker.start("web", at=clock.current.replace(tzinfo=None))


def test_start_at_rejects_overlapping_previous_session(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    with pytest.raises(ValueError, match="earlier than the last recorded event"):
        tracker.start("web", at=clock.current - timedelta(hours=1))


def test_start_at_after_previous_stop_is_allowed(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=1)
    tracker.stop()
    clock.advance(hours=2)
    tracker.start("web", at=clock.current - timedelta(hours=1))

    session = tracker.current_session()
    assert session is not None
    assert session.worked == timedelta(hours=1)
    assert tracker.today_summary().worked == timedelta(hours=2)


def test_start_while_paused_raises(tracker: Tracker) -> None:
    tracker.start("web")
    tracker.pause()
    with pytest.raises(InvalidTransitionError, match="paused"):
        tracker.start("web")


def test_pause_when_idle_raises(tracker: Tracker) -> None:
    with pytest.raises(InvalidTransitionError, match="Nothing to pause"):
        tracker.pause()


def test_pause_twice_raises(tracker: Tracker) -> None:
    tracker.start("web")
    tracker.pause()
    with pytest.raises(InvalidTransitionError, match="already paused"):
        tracker.pause()


def test_resume_when_idle_raises(tracker: Tracker) -> None:
    with pytest.raises(InvalidTransitionError, match="No session in progress"):
        tracker.resume()


def test_resume_when_running_raises(tracker: Tracker) -> None:
    tracker.start("web")
    with pytest.raises(InvalidTransitionError, match="already running"):
        tracker.resume()


def test_stop_when_idle_raises(tracker: Tracker) -> None:
    with pytest.raises(InvalidTransitionError, match="nothing to stop"):
        tracker.stop()


def test_pause_resume_stop_flow(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.pause()
    assert tracker.state() == "paused"

    clock.advance(hours=1)  # unpaid gap while paused
    tracker.resume()
    assert tracker.state() == "running"

    clock.advance(minutes=30)
    session = tracker.stop()

    assert tracker.state() == "idle"
    assert session.worked == timedelta(hours=2, minutes=30)
    assert session.wall_time == timedelta(hours=3, minutes=30)
    assert session.ended is not None


def test_stop_while_paused_works(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=4)
    tracker.pause()
    session = tracker.stop()
    assert session.worked == timedelta(hours=4)


def test_stop_at_backdates_the_end(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    ended = clock.current - timedelta(minutes=30)

    session = tracker.stop(at=ended)

    assert tracker.state() == "idle"
    assert session.ended == ended
    assert session.worked == timedelta(hours=1, minutes=30)


def test_stop_at_accepts_the_last_event_time(
    tracker: Tracker, clock: FakeClock
) -> None:
    started = tracker.start("web")
    clock.advance(hours=2)

    session = tracker.stop(at=started.ts)

    assert session.worked == timedelta(0)


def test_stop_at_rejects_a_future_time(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")

    with pytest.raises(ValueError, match="future"):
        tracker.stop(at=clock.current + timedelta(minutes=1))
    assert tracker.state() == "running"


def test_stop_at_rejects_a_naive_time(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")

    with pytest.raises(ValueError, match="timezone-aware"):
        tracker.stop(at=clock.current.replace(tzinfo=None))
    assert tracker.state() == "running"


def test_stop_at_rejects_a_time_before_the_last_event(
    tracker: Tracker, clock: FakeClock
) -> None:
    started = tracker.start("web")
    clock.advance(hours=2)

    with pytest.raises(ValueError, match="earlier than the last recorded event"):
        tracker.stop(at=started.ts - timedelta(minutes=1))
    assert tracker.state() == "running"


def test_persisted_state_survives_reopen(tmp_path, clock: FakeClock) -> None:
    path = tmp_path / "persist.db"
    with Storage(path) as storage:
        Tracker(storage, now=clock).start("web")
    with Storage(path) as storage:
        assert Tracker(storage, now=clock).state() == "running"


# -- intervals and summaries ----------------------------------------------


def test_current_session_includes_live_interval(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=1, minutes=15)
    session = tracker.current_session()
    assert session is not None
    assert session.worked == timedelta(hours=1, minutes=15)
    assert session.ended is None


def test_sessions_is_empty_without_events(tracker: Tracker) -> None:
    assert tracker.sessions() == []


def test_sessions_replay_pauses_and_keep_event_ids(
    tracker: Tracker, clock: FakeClock
) -> None:
    start = tracker.start("web")
    clock.advance(hours=2)
    pause = tracker.pause()
    clock.advance(minutes=10)
    resume = tracker.resume()
    clock.advance(hours=1)
    tracker.stop()
    stop = tracker.last_event
    assert stop is not None

    sessions = tracker.sessions()
    assert len(sessions) == 1
    session = sessions[0]
    assert session.id == start.id
    assert session.started == start.ts
    assert session.ended == stop.ts
    assert session.project == "web"
    assert session.worked == timedelta(hours=3)
    assert [event.id for event in session.events] == [
        start.id,
        pause.id,
        resume.id,
        stop.id,
    ]


def test_sessions_lists_completed_sessions_oldest_first(
    tracker: Tracker, clock: FakeClock
) -> None:
    first = tracker.start("web")
    clock.advance(hours=1)
    tracker.stop()
    second = tracker.start("design")
    clock.advance(minutes=30)
    tracker.stop()

    sessions = tracker.sessions()
    assert [session.id for session in sessions] == [first.id, second.id]
    assert [session.project for session in sessions] == ["web", "design"]
    assert [session.worked for session in sessions] == [
        timedelta(hours=1),
        timedelta(minutes=30),
    ]


def test_sessions_include_live_interval_for_open_session(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=1, minutes=30)

    sessions = tracker.sessions()
    assert len(sessions) == 1
    assert sessions[0].ended is None
    assert sessions[0].worked == timedelta(hours=1, minutes=30)


def test_sessions_filter_by_local_start_day(tracker: Tracker, clock: FakeClock) -> None:
    first_day = clock.current.astimezone().date()
    tracker.start("web")
    clock.advance(hours=1)
    tracker.stop()

    clock.current += timedelta(days=1)
    second_day = clock.current.astimezone().date()
    tracker.start("design")
    clock.advance(hours=1)
    tracker.stop()

    assert [session.project for session in tracker.sessions(first_day)] == ["web"]
    assert [session.project for session in tracker.sessions(second_day)] == ["design"]


def test_today_delta_and_flex_balance(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=9)
    summary = tracker.today_summary()
    assert summary.worked == timedelta(hours=9)
    assert summary.target == DEFAULT_WORKDAY
    assert summary.delta == timedelta(hours=1)
    assert tracker.flex_balance() == timedelta(hours=1)


def test_delta_counts_down_while_running(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=4)
    assert tracker.today_summary().delta == -timedelta(hours=4)
    clock.advance(hours=2)
    assert tracker.today_summary().delta == -timedelta(hours=2)


def test_flex_balance_spans_days(tracker: Tracker, clock: FakeClock) -> None:
    # Day 1: work 9h -> +1h flex
    tracker.start("web")
    clock.advance(hours=9)
    tracker.stop()

    # Day 2: different project, work 7h -> -1h, net balance 0
    clock.current = clock.current + timedelta(days=1)
    tracker.start("design")
    clock.advance(hours=7)
    tracker.stop()

    summaries = tracker.day_summaries()
    assert [summary.delta for summary in summaries] == [
        timedelta(hours=1),
        -timedelta(hours=1),
    ]
    assert tracker.flex_balance() == timedelta(0)


def test_configured_workday_target(tracker: Tracker, clock: FakeClock) -> None:
    tracker.storage.set_setting("workday_minutes", "360")  # 6h workday
    tracker.start("web")
    clock.advance(hours=4)
    summary = tracker.today_summary()
    assert summary.target == timedelta(hours=6)
    assert summary.delta == -timedelta(hours=2)
    assert tracker.target() == timedelta(hours=6)


def test_default_target_when_unset(tracker: Tracker) -> None:
    assert tracker.target() == timedelta(hours=8)


def test_flex_buffer_defaults_to_zero(tracker: Tracker) -> None:
    assert tracker.flex_buffer() == timedelta(0)


def test_manual_day_contributes_to_flex_and_projects(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    entry = tracker.log_day(day, timedelta(hours=7), "web")

    assert entry.day == day
    assert entry.minutes == 7 * 60
    assert entry.project == "web"
    assert tracker.today_summary().worked == timedelta(hours=7)
    assert tracker.today_summary().delta == -timedelta(hours=1)
    assert tracker.flex_balance() == -timedelta(hours=1)
    assert tracker.project_days()["web"][0].worked == timedelta(hours=7)


def test_manual_day_can_fill_in_an_untracked_day(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date() - timedelta(days=2)
    tracker.log_day(day, timedelta(hours=9), "web")

    summaries = tracker.day_summaries()
    assert [summary.day for summary in summaries] == [day]
    assert summaries[0].worked == timedelta(hours=9)
    assert summaries[0].delta == timedelta(hours=1)
    assert tracker.flex_balance() == timedelta(hours=1)


def test_manual_day_adds_to_tracked_time(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()

    tracker.log_day(day, timedelta(hours=3), "design")

    assert tracker.today_summary().worked == timedelta(hours=5)
    project_days = tracker.project_days()
    assert project_days["web"][0].worked == timedelta(hours=2)
    assert project_days["design"][0].worked == timedelta(hours=3)


def test_manual_replacement_overrides_all_time_for_the_day(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()
    tracker.log_day(day, timedelta(hours=3), "web")

    tracker.log_day(day, timedelta(hours=6), "design", replace=True)

    assert tracker.today_summary().worked == timedelta(hours=6)
    assert tracker.flex_balance() == -timedelta(hours=2)
    project_days = tracker.project_days()
    assert set(project_days) == {"design"}
    assert project_days["design"][0].worked == timedelta(hours=6)


def test_manual_add_after_replacement_is_rejected(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    tracker.log_day(day, timedelta(hours=8), "web", replace=True)

    with pytest.raises(ValueError, match="overriding entry"):
        tracker.log_day(day, timedelta(hours=1), "web")


def test_manual_day_without_project_only_affects_flex(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    tracker.log_day(day, timedelta(hours=8))

    assert tracker.project_days() == {}
    assert tracker.today_summary().worked == timedelta(hours=8)
    assert tracker.flex_balance() == timedelta(0)


def test_manual_replacement_without_project_hides_tracked_projects(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()

    tracker.log_day(day, timedelta(hours=8), replace=True)

    assert tracker.project_days() == {}
    assert tracker.today_summary().worked == timedelta(hours=8)


def test_manual_day_rejects_future_dates(tracker: Tracker, clock: FakeClock) -> None:
    day = clock.current.astimezone().date() + timedelta(days=1)
    with pytest.raises(ValueError, match="future"):
        tracker.log_day(day, timedelta(hours=8))


def test_manual_day_rejects_non_positive_time(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    with pytest.raises(ValueError, match="at least one minute"):
        tracker.log_day(day, timedelta(0))


def test_away_day_is_neutral_for_flex(tracker: Tracker, clock: FakeClock) -> None:
    day = clock.current.astimezone().date()
    entry = tracker.log_away_day(day, "vacation")

    assert entry.kind == "vacation"
    assert entry.project is None
    assert entry.minutes == 8 * 60
    summary = tracker.today_summary()
    assert summary.worked == timedelta(0)
    assert summary.away == timedelta(hours=8)
    assert summary.away_kinds == ("vacation",)
    assert summary.delta == timedelta(0)
    assert tracker.flex_balance() == timedelta(0)
    assert tracker.project_days() == {}


def test_away_day_uses_the_configured_workday(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.storage.set_setting("workday_minutes", "390")  # 6h30 workday
    day = clock.current.astimezone().date()
    entry = tracker.log_away_day(day, "sick")

    assert entry.minutes == 390
    summary = tracker.today_summary()
    assert summary.away == timedelta(hours=6, minutes=30)
    assert summary.target == timedelta(hours=6, minutes=30)
    assert summary.delta == timedelta(0)


def test_away_day_ignores_worked_time_for_flex(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()

    tracker.log_away_day(day, "sick")

    summary = tracker.today_summary()
    assert summary.worked == timedelta(hours=2)
    assert summary.away == timedelta(hours=8)
    assert summary.delta == timedelta(0)
    assert tracker.flex_balance() == timedelta(0)
    assert tracker.project_days()["web"][0].worked == timedelta(hours=2)


def test_away_replacement_discards_worked_time(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()
    tracker.log_day(day, timedelta(hours=3), "web")

    tracker.log_away_day(day, "vacation", replace=True)

    summary = tracker.today_summary()
    assert summary.worked == timedelta(0)
    assert summary.away == timedelta(hours=8)
    assert summary.away_kinds == ("vacation",)
    assert summary.delta == timedelta(0)
    assert tracker.project_days() == {}


def test_away_kinds_combine_and_follow_replacements(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    tracker.log_away_day(day, "sick")
    tracker.log_away_day(day, "vacation")

    summary = next(s for s in tracker.day_summaries() if s.day == day)
    assert summary.away_kinds == ("sick", "vacation")

    tracker.log_away_day(day, "vacation", replace=True)

    summary = next(s for s in tracker.day_summaries() if s.day == day)
    assert summary.away_kinds == ("vacation",)


def test_away_rejects_unknown_kind(tracker: Tracker, clock: FakeClock) -> None:
    day = clock.current.astimezone().date()
    with pytest.raises(ValueError, match="unknown away kind"):
        tracker.log_away_day(day, "holiday")


def test_logged_entries_lists_and_filters_by_day(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    first = tracker.log_day(day, timedelta(hours=1), "web")
    previous = tracker.log_day(day - timedelta(days=1), timedelta(hours=2), "design")

    assert tracker.logged_entries() == [previous, first]
    assert tracker.logged_entries(day) == [first]
    assert tracker.logged_entries(day - timedelta(days=2)) == []


def test_remove_logged_entry_leaves_events_untouched(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()
    entry = tracker.log_day(day, timedelta(hours=3), "design")
    events = tracker.storage.events()

    assert tracker.remove_logged_entry(entry.id) == entry

    assert tracker.logged_entries() == []
    assert tracker.storage.events() == events
    assert tracker.today_summary().worked == timedelta(hours=2)
    assert tracker.today_summary().delta == -timedelta(hours=6)
    assert tracker.flex_balance() == -timedelta(hours=6)
    assert set(tracker.project_days()) == {"web"}
    assert tracker.project_days()["web"][0].worked == timedelta(hours=2)


def test_remove_logged_day_with_id_keeps_other_entries(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    first = tracker.log_day(day, timedelta(hours=1), "web")
    second = tracker.log_day(day, timedelta(minutes=30), "design")

    assert tracker.remove_logged_day(day, entry_id=second.id) == second

    assert tracker.logged_entries(day) == [first]
    assert tracker.today_summary().worked == timedelta(hours=1)
    assert set(tracker.project_days()) == {"web"}


def test_remove_logged_day_needs_an_id_when_the_day_has_several_entries(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    tracker.log_day(day, timedelta(hours=1), "web")
    tracker.log_day(day, timedelta(minutes=30), "design")

    with pytest.raises(ValueError, match="has 2 logged entries"):
        tracker.remove_logged_day(day)

    assert len(tracker.logged_entries(day)) == 2


def test_remove_logged_entry_rejects_unknown_id_and_wrong_day(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    entry = tracker.log_day(day, timedelta(hours=1), "web")

    with pytest.raises(ValueError, match="no logged entry with id 999"):
        tracker.remove_logged_entry(999)
    with pytest.raises(ValueError, match="is not on"):
        tracker.remove_logged_entry(entry.id, day + timedelta(days=1))
    with pytest.raises(ValueError, match="is not on"):
        tracker.remove_logged_day(day, entry_id=999)

    assert tracker.logged_entries() == [entry]


def test_remove_logged_day_with_no_entries_errors(
    tracker: Tracker, clock: FakeClock
) -> None:
    day = clock.current.astimezone().date()
    with pytest.raises(ValueError, match="no logged entries on"):
        tracker.remove_logged_day(day)


def test_remove_away_entry_restores_flex(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()
    entry = tracker.log_away_day(day, "sick")
    assert tracker.today_summary().delta == timedelta(0)

    tracker.remove_logged_entry(entry.id)

    summary = tracker.today_summary()
    assert summary.away == timedelta(0)
    assert summary.worked == timedelta(hours=2)
    assert summary.delta == -timedelta(hours=6)
    assert tracker.flex_balance() == -timedelta(hours=6)


def test_remove_override_restores_tracked_time(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.stop()
    day = clock.current.astimezone().date()
    override = tracker.log_day(day, timedelta(hours=6), "design", replace=True)
    assert set(tracker.project_days()) == {"design"}

    tracker.remove_logged_entry(override.id)

    assert tracker.today_summary().worked == timedelta(hours=2)
    assert tracker.today_summary().delta == -timedelta(hours=6)
    assert set(tracker.project_days()) == {"web"}
    assert tracker.log_day(day, timedelta(hours=1), "design").day == day


def test_flex_buffer_is_added_to_the_balance(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.storage.set_setting("flex_buffer_minutes", "90")  # +1h30 initial flex
    tracker.start("web")
    clock.advance(hours=9)  # +1h today

    assert tracker.flex_buffer() == timedelta(hours=1, minutes=30)
    assert tracker.flex_balance() == timedelta(hours=2, minutes=30)


def test_negative_flex_buffer_is_supported(tracker: Tracker) -> None:
    tracker.storage.set_setting("flex_buffer_minutes", "-120")
    assert tracker.flex_buffer() == timedelta(hours=-2)
    assert tracker.flex_balance() == timedelta(hours=-2)


def test_invalid_flex_buffer_is_ignored(tracker: Tracker) -> None:
    tracker.storage.set_setting("flex_buffer_minutes", "banana")
    assert tracker.flex_buffer() == timedelta(0)


def test_interval_crossing_midnight_belongs_to_start_day(
    tracker: Tracker, clock: FakeClock
) -> None:
    # Let astimezone() resolve the local offset for that date rather than
    # reusing today's fixed offset, which may differ across DST changes.
    start_local = datetime(2026, 10, 20, 23, 0).astimezone()
    clock.current = start_local.astimezone(UTC)
    tracker.start("web")
    clock.advance(hours=2)  # crosses local midnight into 2026-10-21
    tracker.stop()

    summaries = tracker.day_summaries()
    assert [summary.day for summary in summaries] == [start_local.date()]
    assert summaries[0].worked == timedelta(hours=2)


# -- projects --------------------------------------------------------------


def test_start_requires_project(tracker: Tracker) -> None:
    with pytest.raises(ValueError, match="project"):
        tracker.start("   ")


def test_session_and_intervals_carry_project(
    tracker: Tracker, clock: FakeClock
) -> None:
    tracker.start("web")
    clock.advance(hours=2)
    tracker.pause()
    clock.advance(minutes=10)
    tracker.resume()
    clock.advance(minutes=30)
    session = tracker.stop()

    assert session.project == "web"
    assert session.intervals
    assert all(interval.project == "web" for interval in session.intervals)
    assert all(interval.project == "web" for interval in tracker.intervals())


def test_default_project_roundtrip(tracker: Tracker) -> None:
    assert tracker.default_project is None
    tracker.storage.set_setting("default_project", "web")
    assert tracker.default_project == "web"
    tracker.storage.set_setting("default_project", "   ")
    assert tracker.default_project is None


def test_flex_is_global_across_projects(tracker: Tracker, clock: FakeClock) -> None:
    # Two projects, 4h each on the same day: the 8h target is met exactly.
    tracker.start("web")
    clock.advance(hours=4)
    tracker.stop()
    tracker.start("design")
    clock.advance(hours=4)
    tracker.stop()

    summary = tracker.today_summary()
    assert summary.worked == timedelta(hours=8)
    assert summary.delta == timedelta(0)
    assert tracker.flex_balance() == timedelta(0)

    project_days = tracker.project_days()
    assert set(project_days) == {"web", "design"}
    assert project_days["web"][0].worked == timedelta(hours=4)
    assert project_days["design"][0].worked == timedelta(hours=4)


def test_project_days_spans_days(tracker: Tracker, clock: FakeClock) -> None:
    tracker.start("web")
    clock.advance(hours=9)
    tracker.stop()
    clock.current = clock.current + timedelta(days=1)
    tracker.start("design")
    clock.advance(hours=7)
    tracker.stop()

    project_days = tracker.project_days()
    assert list(project_days) == ["design", "web"]
    assert sum((day.worked for day in project_days["web"]), timedelta(0)) == (
        timedelta(hours=9)
    )
    assert sum((day.worked for day in project_days["design"]), timedelta(0)) == (
        timedelta(hours=7)
    )
    # Flex stays global: +1h and -1h net out regardless of project.
    assert tracker.flex_balance() == timedelta(0)


def test_legacy_db_without_project_column_is_migrated(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "event_type TEXT NOT NULL, "
        "ts TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO events (event_type, ts) VALUES "
        "('start', '2026-10-20T07:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO events (event_type, ts) VALUES "
        "('stop', '2026-10-20T09:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    with Storage(path) as storage:
        events = storage.events()
        assert [event.project for event in events] == [None, None]
        tracker = Tracker(storage)
        intervals = tracker.intervals()
        assert len(intervals) == 1
        assert intervals[0].project == ""
        assert set(tracker.project_days()) == {""}

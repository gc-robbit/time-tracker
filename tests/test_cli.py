import os
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time

import pytest

from time_tracker.cli import _resolve_period, _resolve_start_time, main
from time_tracker.storage import Storage
from time_tracker.tracker import Tracker


def _day(days_ago: int = 0) -> str:
    return (datetime.now().astimezone().date() - timedelta(days=days_ago)).isoformat()


def _logged_entry_ids() -> list[int]:
    with Storage() as storage:
        return [entry.id for entry in storage.manual_entries()]


@pytest.fixture
def amsterdam_tz() -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("changing the local timezone requires time.tzset()")
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Amsterdam"
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


class FixedClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


@pytest.fixture(autouse=True)
def cli_db(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TIME_TRACKER_DB", str(tmp_path / "cli.db"))


def test_no_args_shows_status(capsys) -> None:
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "Status" in out
    assert "idle" in out


def test_watch_requires_an_interactive_terminal(capsys) -> None:
    assert main(["watch"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "interactive terminal" in captured.err
    assert "time-tracker status" in captured.err


def test_full_flow(capsys) -> None:
    assert main(["start", "web"]) == 0
    assert "Started 'web' at" in capsys.readouterr().out

    assert main(["status"]) == 0
    status = capsys.readouterr().out
    assert "running" in status
    assert "web" in status

    assert main(["pause"]) == 0
    assert "Paused at" in capsys.readouterr().out

    assert main(["status"]) == 0
    assert "paused" in capsys.readouterr().out

    assert main(["continue"]) == 0
    assert "Resumed at" in capsys.readouterr().out

    assert main(["pause"]) == 0
    capsys.readouterr()
    assert main(["resume"]) == 0
    assert "Resumed at" in capsys.readouterr().out

    for alias in ("lunch", "out"):
        assert main([alias]) == 0
        assert "Paused at" in capsys.readouterr().out
        assert main(["back"]) == 0
        assert "Resumed at" in capsys.readouterr().out

    assert main(["stop"]) == 0
    out = capsys.readouterr().out
    assert "Stopped at" in out
    assert "Session 'web' worked" in out

    assert main(["status"]) == 0
    assert "idle" in capsys.readouterr().out


def test_double_start_fails(capsys) -> None:
    assert main(["start", "web"]) == 0
    capsys.readouterr()
    assert main(["start", "web"]) == 1
    assert "already running" in capsys.readouterr().err


def test_stop_when_idle_fails(capsys) -> None:
    assert main(["stop"]) == 1
    assert "nothing to stop" in capsys.readouterr().err


def test_pause_when_idle_fails(capsys) -> None:
    assert main(["pause"]) == 1
    assert "Nothing to pause" in capsys.readouterr().err


def test_report_with_no_data(capsys) -> None:
    assert main(["report"]) == 0
    assert "No time tracked yet" in capsys.readouterr().out


def test_report_after_tracking(capsys) -> None:
    assert main(["start", "web"]) == 0
    assert main(["stop"]) == 0
    capsys.readouterr()
    assert main(["report"]) == 0
    out = capsys.readouterr().out
    assert "Project: web" not in out
    assert "Flex (global):" in out
    assert "Balance" in out


def test_global_report_skips_project_aggregation(capsys, monkeypatch) -> None:
    def fail_if_called(self) -> None:
        raise AssertionError("global report should not aggregate project days")

    monkeypatch.setattr(Tracker, "project_days", fail_if_called)

    assert main(["report"]) == 0
    assert "No time tracked yet" in capsys.readouterr().out


def test_report_day_shows_sessions_events_and_manual_entries(capsys) -> None:
    day = date.fromisoformat(_day(1))
    with Storage() as storage:
        start = datetime.combine(day, dt_time(9, 0)).astimezone(UTC)
        pause = start + timedelta(hours=1)
        resume = pause + timedelta(minutes=10)
        stop = resume + timedelta(hours=1)
        storage.add_event("start", start, project="web")
        storage.add_event("pause", pause)
        storage.add_event("resume", resume)
        storage.add_event("stop", stop)
        storage.add_manual_entry(day, 30, project="docs")

    assert main(["report", "--day", day.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "Flex (global):" in out
    assert f"Tracked sessions starting on {day.isoformat()}:" in out
    assert "Worked" in out
    assert "2:00" in out  # two one-hour intervals, minus the ten-minute pause
    assert "Events for these sessions:" in out
    assert "pause" in out
    assert "resume" in out
    assert "stop" in out
    assert f"Manual entries on {day.isoformat()}:" in out
    assert "docs" in out
    assert "2:30" in out  # tracked time plus the manual entry in the flex row


def test_report_day_event_table_shows_local_dates(capsys) -> None:
    day = date.fromisoformat(_day(1))
    with Storage() as storage:
        start = datetime.combine(day, dt_time(23, 0)).astimezone(UTC)
        stop = datetime.combine(day + timedelta(days=1), dt_time(1, 0)).astimezone(UTC)
        storage.add_event("start", start, project="web")
        storage.add_event("stop", stop)

    assert main(["report", "--day", day.isoformat()]) == 0
    out = capsys.readouterr().out
    assert day.isoformat() in out
    assert (day + timedelta(days=1)).isoformat() in out


def test_report_day_with_no_data(capsys) -> None:
    day = _day(1)
    assert main(["report", "--day", day]) == 0
    out = capsys.readouterr().out
    assert "No time tracked on" in out
    assert "No tracked sessions starting on" in out
    assert "No logged entries." in out


def test_report_day_shows_open_session_as_now(capsys) -> None:
    assert main(["start", "web"]) == 0
    capsys.readouterr()

    assert main(["report", "--day", "today"]) == 0
    assert "now" in capsys.readouterr().out


@pytest.mark.parametrize(
    "extra",
    [
        ["--start", "2026-01-01"],
        ["--end", "2026-01-02"],
        ["--range", "this-month"],
        ["web"],
        ["--all"],
    ],
)
def test_report_day_rejects_other_filters(capsys, extra) -> None:
    assert main(["report", "--day", "yesterday", *extra]) == 1
    assert "cannot combine --day" in capsys.readouterr().err


def test_report_day_rejects_future_date(capsys) -> None:
    future = (datetime.now().astimezone().date() + timedelta(days=1)).isoformat()
    assert main(["report", "--day", future]) == 1
    assert "must not be in the future" in capsys.readouterr().err


def test_start_at_specific_time(capsys) -> None:
    assert main(["start", "web", "--at", "00:00"]) == 0
    out = capsys.readouterr().out
    assert "Started 'web' at 00:00:00" in out

    assert main(["stop"]) == 0


def test_stop_at_a_past_time(capsys) -> None:
    local_now = datetime.now(UTC).astimezone().replace(microsecond=0)
    started = local_now - timedelta(hours=2)
    ended = started + timedelta(hours=1)
    with Storage() as storage:
        Tracker(storage, now=lambda: started).start("web")

    at = f"{ended.date().isoformat()} {ended:%H:%M:%S}"
    assert main(["stop", "--at", at]) == 0
    out = capsys.readouterr().out
    assert f"Stopped at {ended:%H:%M:%S}" in out
    assert "Session 'web' worked 1:00" in out


def test_stop_at_accepts_a_relative_date(capsys) -> None:
    yesterday = datetime.now().astimezone().date() - timedelta(days=1)
    started = datetime.combine(yesterday, dt_time(10, 0)).astimezone()
    with Storage() as storage:
        Tracker(storage, now=lambda: started).start("web")

    assert main(["stop", "--at", "yesterday 17:30"]) == 0
    out = capsys.readouterr().out
    assert "Stopped at 17:30:00" in out
    assert "Session 'web' worked 7:30" in out


def test_stop_at_rejects_a_time_before_the_session_started(capsys) -> None:
    local_now = datetime.now(UTC).astimezone()
    started = local_now - timedelta(minutes=30)
    with Storage() as storage:
        Tracker(storage, now=lambda: started).start("web")

    before = started - timedelta(minutes=1)
    at = f"{before.date().isoformat()} {before:%H:%M:%S}"
    assert main(["stop", "--at", at]) == 1
    assert "earlier than the last recorded event" in capsys.readouterr().err


def test_stop_at_rejects_a_future_time(capsys) -> None:
    assert main(["start", "web"]) == 0
    capsys.readouterr()

    tomorrow = datetime.now().astimezone() + timedelta(days=1)
    at = f"{tomorrow.date().isoformat()} {tomorrow:%H:%M:%S}"
    assert main(["stop", "--at", at]) == 1
    assert "future" in capsys.readouterr().err


def test_stop_at_rejects_an_invalid_time(capsys) -> None:
    assert main(["start", "web"]) == 0
    capsys.readouterr()

    assert main(["stop", "--at", "banana"]) == 1
    assert "invalid time" in capsys.readouterr().err


def test_start_at_nonexistent_local_time_fails(amsterdam_tz) -> None:
    clock = FixedClock(datetime(2026, 3, 29, 12, 0, tzinfo=UTC))

    with pytest.raises(ValueError, match="does not exist"):
        _resolve_start_time(clock, "02:30")


def test_start_at_ambiguous_local_time_uses_first_occurrence(amsterdam_tz) -> None:
    clock = FixedClock(datetime(2026, 10, 25, 12, 0, tzinfo=UTC))

    resolved = _resolve_start_time(clock, "02:30")

    assert resolved is not None
    assert resolved.astimezone(UTC) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)


def test_start_at_invalid_time_fails(capsys) -> None:
    assert main(["start", "web", "--at", "25:00"]) == 1
    assert "invalid time" in capsys.readouterr().err


def test_start_without_project_fails(capsys) -> None:
    assert main(["start"]) == 1
    err = capsys.readouterr().err
    assert "no project given" in err
    assert "default_project" in err


def test_first_started_project_becomes_default(capsys) -> None:
    assert main(["start", "web"]) == 0
    out = capsys.readouterr().out
    assert "Set 'web' as the default project." in out
    assert main(["stop"]) == 0
    capsys.readouterr()

    assert main(["config"]) == 0
    assert "Default project: web" in capsys.readouterr().out

    assert main(["start"]) == 0
    out = capsys.readouterr().out
    assert "Started 'web' at" in out
    assert "as the default project" not in out
    assert main(["stop"]) == 0


def test_failed_start_does_not_set_default(capsys) -> None:
    assert main(["start", "web", "--at", "25:00"]) == 1
    capsys.readouterr()

    assert main(["config"]) == 0
    assert "Default project: (not set)" in capsys.readouterr().out


def test_default_project_is_used_when_omitted(capsys) -> None:
    assert main(["config", "default_project", "web"]) == 0
    capsys.readouterr()

    assert main(["start"]) == 0
    assert "Started 'web' at" in capsys.readouterr().out
    assert main(["stop"]) == 0


def test_explicit_project_overrides_default(capsys) -> None:
    assert main(["config", "default_project", "web"]) == 0
    capsys.readouterr()

    assert main(["start", "design"]) == 0
    assert "Started 'design' at" in capsys.readouterr().out
    assert main(["stop"]) == 0

    assert main(["config"]) == 0
    assert "Default project: web" in capsys.readouterr().out


def test_report_per_project(capsys) -> None:
    assert main(["start", "web"]) == 0
    assert main(["stop"]) == 0
    assert main(["start", "design"]) == 0
    assert main(["stop"]) == 0
    capsys.readouterr()

    assert main(["report", "web"]) == 0
    out = capsys.readouterr().out
    assert "web" in out
    assert "design" not in out
    assert "Flex" not in out

    assert main(["report", "nope"]) == 0
    assert "No time tracked for project 'nope'" in capsys.readouterr().out

    assert main(["report"]) == 0
    out = capsys.readouterr().out
    assert "Project: web" not in out
    assert "Project: design" not in out
    assert "Flex (global):" in out

    assert main(["report", "--all"]) == 0
    out = capsys.readouterr().out
    assert "Project: web" in out
    assert "Project: design" in out


def test_report_date_range(capsys) -> None:
    older = _day(5)
    middle = _day(4)
    newer = _day(2)
    assert main(["log", older, "9h", "web"]) == 0
    assert main(["log", middle, "7h", "web"]) == 0
    assert main(["log", newer, "6h", "design"]) == 0
    capsys.readouterr()

    assert main(["report", "--start", middle, "--end", newer]) == 0
    out = capsys.readouterr().out
    assert middle in out
    assert newer in out
    assert older not in out
    # The balance from before the range is carried in.
    assert "Starting balance: +1:00" in out

    assert main(["report", "--all", "--end", middle]) == 0
    out = capsys.readouterr().out
    assert "Project: web" in out
    assert "Project: design" not in out
    assert older in out
    assert newer not in out


def test_report_defaults_to_the_current_month(capsys) -> None:
    today = datetime.now().astimezone().date()
    previous_month = today.replace(day=1) - timedelta(days=1)
    assert main(["log", previous_month.isoformat(), "9h", "web"]) == 0
    assert main(["log", today.isoformat(), "6h", "web"]) == 0
    capsys.readouterr()

    assert main(["report"]) == 0
    out = capsys.readouterr().out
    assert today.isoformat() in out
    assert previous_month.isoformat() not in out
    # Flex from before the current month is carried in as the starting balance.
    assert "Starting balance: +1:00" in out


@pytest.mark.parametrize(
    ("today", "period", "expected"),
    [
        (date(2026, 11, 13), "this-month", (date(2026, 11, 1), date(2026, 11, 13))),
        (date(2026, 11, 13), "last-month", (date(2026, 10, 1), date(2026, 10, 31))),
        (date(2026, 1, 15), "last-month", (date(2025, 12, 1), date(2025, 12, 31))),
        (date(2026, 11, 13), "this-week", (date(2026, 11, 9), date(2026, 11, 13))),
        (date(2026, 11, 13), "last-week", (date(2026, 11, 2), date(2026, 11, 8))),
        (date(2026, 11, 13), "this-year", (date(2026, 1, 1), date(2026, 11, 13))),
        (date(2026, 11, 13), "last-year", (date(2025, 1, 1), date(2025, 12, 31))),
    ],
)
def test_resolve_period(today: date, period: str, expected: tuple[date, date]) -> None:
    assert _resolve_period(today, period) == expected


def test_report_range_last_month(capsys) -> None:
    today = datetime.now().astimezone().date()
    last_month_end = today.replace(day=1) - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    before = last_month_start - timedelta(days=1)

    assert main(["log", before.isoformat(), "9h", "web"]) == 0
    assert main(["log", last_month_start.isoformat(), "7h", "design"]) == 0
    assert main(["log", today.isoformat(), "6h", "web"]) == 0
    capsys.readouterr()

    assert main(["report", "--range", "last-month"]) == 0
    out = capsys.readouterr().out
    assert last_month_start.isoformat() in out
    assert today.isoformat() not in out
    assert before.isoformat() not in out
    # The flex from before the range is carried into it.
    assert "Starting balance: +1:00" in out

    assert main(["report", "design", "--range", "last-month"]) == 0
    out = capsys.readouterr().out
    assert "Project: design" in out
    assert last_month_start.isoformat() in out
    assert today.isoformat() not in out

    assert main(["report", "--all", "--range", "last-month"]) == 0
    out = capsys.readouterr().out
    assert "Project: design" in out
    assert "Project: web" not in out


def test_report_range_with_no_tracked_time(capsys) -> None:
    today = datetime.now().astimezone().date()
    last_month_end = today.replace(day=1) - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    assert main(["log", today.isoformat(), "6h", "web"]) == 0
    capsys.readouterr()

    assert main(["report", "--range", "last-month"]) == 0
    out = capsys.readouterr().out
    assert (
        f"No time tracked between "
        f"{last_month_start.isoformat()} and {last_month_end.isoformat()}." in out
    )
    assert "Flex (global):" not in out


def test_report_rejects_conflicting_or_invalid_ranges(capsys) -> None:
    assert main(["report", "web", "--all"]) == 1
    assert "cannot combine" in capsys.readouterr().err

    assert main(["report", "--start", _day(1), "--end", _day(3)]) == 1
    assert "start date must not be after end date" in capsys.readouterr().err

    assert main(["report", "--range", "last-month", "--start", _day(1)]) == 1
    assert "cannot combine --range with --start/--end" in capsys.readouterr().err

    assert main(["report", "--range", "last-month", "--end", _day(1)]) == 1
    assert "cannot combine --range with --start/--end" in capsys.readouterr().err


def test_config_show_includes_default_project(capsys) -> None:
    assert main(["config"]) == 0
    out = capsys.readouterr().out
    assert "8h" in out
    assert "Initial flex buffer: +0:00" in out
    assert "(not set)" in out

    assert main(["config", "default_project", "web"]) == 0
    capsys.readouterr()
    assert main(["config"]) == 0
    assert "Default project: web" in capsys.readouterr().out


def test_config_empty_default_project(capsys) -> None:
    assert main(["config", "default_project", " "]) == 1
    assert "must not be empty" in capsys.readouterr().err


def test_config_show_and_set(capsys) -> None:
    assert main(["config"]) == 0
    assert "8h" in capsys.readouterr().out

    assert main(["config", "workday", "6h30m"]) == 0
    assert "6h30m" in capsys.readouterr().out

    assert main(["config"]) == 0
    assert "6h30m" in capsys.readouterr().out


def test_config_invalid_duration(capsys) -> None:
    assert main(["config", "workday", "banana"]) == 1
    assert "invalid duration" in capsys.readouterr().err


def test_config_flex_buffer(capsys) -> None:
    assert main(["config", "flex_buffer", "1h30m"]) == 0
    assert "Initial flex buffer set to +1:30." in capsys.readouterr().out

    assert main(["config"]) == 0
    assert "Initial flex buffer: +1:30" in capsys.readouterr().out

    assert main(["config", "flex_buffer", "-2h"]) == 0
    assert "Initial flex buffer set to -2:00." in capsys.readouterr().out

    assert main(["config"]) == 0
    assert "Initial flex buffer: -2:00" in capsys.readouterr().out


def test_config_invalid_flex_buffer(capsys) -> None:
    assert main(["config", "flex_buffer", "banana"]) == 1
    assert "invalid duration" in capsys.readouterr().err


def test_flex_buffer_in_status_and_report(capsys) -> None:
    assert main(["config", "flex_buffer", "2h"]) == 0
    capsys.readouterr()

    assert main(["status"]) == 0
    assert "Flex   : +2:00 overall" in capsys.readouterr().out

    assert main(["start", "web"]) == 0
    assert main(["stop"]) == 0
    capsys.readouterr()

    assert main(["report"]) == 0
    out = capsys.readouterr().out
    assert "Starting balance: +2:00" in out


def test_config_missing_value(capsys) -> None:
    assert main(["config", "workday"]) == 1
    assert "missing value" in capsys.readouterr().err


def test_log_manual_day_and_report(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "7h30m", "web"]) == 0
    out = capsys.readouterr().out
    assert f"Logged 7:30 for 'web' on {day}" in out
    assert "day total 7:30" in out

    assert main(["log", day, "30m", "web"]) == 0
    assert "day total 8:00" in capsys.readouterr().out

    assert main(["report", "--all", "--start", day]) == 0
    out = capsys.readouterr().out
    assert "Project: web" in out
    assert day in out
    assert "8:00" in out
    assert main(["report", "--start", day]) == 0
    out = capsys.readouterr().out
    assert day in out
    assert "8:00" in out


def test_first_logged_project_becomes_default(capsys) -> None:
    day = _day(2)
    assert main(["log", day, "8h", "web"]) == 0
    assert "Set 'web' as the default project." in capsys.readouterr().out

    assert main(["config"]) == 0
    assert "Default project: web" in capsys.readouterr().out


def test_log_uses_default_project(capsys) -> None:
    assert main(["config", "default_project", "web"]) == 0
    capsys.readouterr()

    day = _day(2)
    assert main(["log", day, "8h"]) == 0
    assert f"Logged 8:00 for 'web' on {day}" in capsys.readouterr().out


def test_log_accepts_relative_dates(capsys) -> None:
    assert main(["log", "yesterday", "8h", "web"]) == 0
    assert _day(1) in capsys.readouterr().out

    assert main(["log", "today", "1h", "web"]) == 0
    assert _day() in capsys.readouterr().out


def test_log_away_time_and_report(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "--vacay"]) == 0
    out = capsys.readouterr().out
    assert f"Logged 8:00 vacation on {day}" in out
    assert "day total 0:00 worked + 8:00 away" in out

    assert main(["report", "--all", "--start", day]) == 0
    out = capsys.readouterr().out
    assert "Away" in out
    assert "Away type" in out
    assert "vacation" in out
    assert day in out
    assert "0:00" in out
    assert "8:00" in out
    assert "+0:00" in out
    # Away time is not counted as project work.
    assert "Project:" not in out


def test_log_leave_uses_the_configured_workday(capsys) -> None:
    assert main(["config", "workday", "6h30m"]) == 0
    capsys.readouterr()

    day = _day(1)
    assert main(["log", day, "--sick"]) == 0
    out = capsys.readouterr().out
    assert f"Logged 6:30 sick on {day}" in out
    assert "day total 0:00 worked + 6:30 away" in out


def test_log_leave_rejects_a_duration(capsys) -> None:
    assert main(["log", _day(), "4h", "--sick"]) == 1
    assert "leave is always a full workday" in capsys.readouterr().err


def test_log_rejects_leave_and_work_flags_together(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["log", _day(), "--sick", "--vacay"])
    assert "not allowed with argument" in capsys.readouterr().err


def test_log_requires_a_duration_or_leave(capsys) -> None:
    assert main(["log", _day()]) == 1
    assert "missing duration" in capsys.readouterr().err


def test_log_away_replaces_the_day(capsys) -> None:
    day = _day(2)
    assert main(["log", day, "6h", "web"]) == 0
    capsys.readouterr()

    assert main(["log", day, "--sick", "--replace"]) == 0
    out = capsys.readouterr().out
    assert f"Replaced all time on {day} with 8:00 sick" in out
    assert "day total 0:00 worked + 8:00 away" in out

    assert main(["report", "--start", day]) == 0
    assert "0:00" in capsys.readouterr().out


def test_status_shows_away_time(capsys) -> None:
    assert main(["log", "today", "--vacay"]) == 0
    capsys.readouterr()

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Today  : 0:00 worked + 8:00 away / 8:00 target" in out
    assert "Delta  : +0:00" in out


def test_log_replace_overrides_the_day(capsys) -> None:
    day = _day(3)
    assert main(["log", day, "8h", "web"]) == 0
    capsys.readouterr()

    assert main(["log", day, "7h", "design", "--replace"]) == 0
    out = capsys.readouterr().out
    assert f"Replaced all time on {day} with 7:00 for 'design'" in out
    assert "day total 7:00" in out

    assert main(["report", "--all", "--start", day]) == 0
    out = capsys.readouterr().out
    assert "Project: design" in out
    assert "Project: web" not in out


def test_log_without_project_only_affects_global_flex(capsys) -> None:
    day = _day(4)
    assert main(["log", day, "8h"]) == 0
    capsys.readouterr()

    assert main(["report", "--start", day]) == 0
    out = capsys.readouterr().out
    assert "No time tracked yet" not in out
    assert "Flex (global):" in out
    assert "Project:" not in out


def test_log_rejects_invalid_input(capsys) -> None:
    assert main(["log", "not-a-date", "8h"]) == 1
    assert "invalid date" in capsys.readouterr().err

    assert main(["log", _day(-1), "8h"]) == 1
    assert "future" in capsys.readouterr().err

    assert main(["log", _day(), "0h"]) == 1
    assert "at least one minute" in capsys.readouterr().err

    assert main(["log", _day(), "banana"]) == 1
    assert "invalid duration" in capsys.readouterr().err


def test_log_list_shows_logged_entries(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "7h30m", "web"]) == 0
    assert main(["log", _day(2), "--sick"]) == 0
    capsys.readouterr()

    assert main(["log", "--list"]) == 0
    out = capsys.readouterr().out
    assert "ID" in out
    assert day in out
    assert "web" in out
    assert "7:30" in out
    assert "sick leave" in out
    assert "override" not in out

    assert main(["log", "--list", day]) == 0
    out = capsys.readouterr().out
    assert "web" in out
    assert "sick leave" not in out


def test_log_list_when_empty(capsys) -> None:
    assert main(["log", "--list"]) == 0
    assert capsys.readouterr().out.strip() == "No logged entries."


def test_log_list_marks_overrides(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "6h", "web", "--replace"]) == 0
    capsys.readouterr()

    assert main(["log", "--list"]) == 0
    out = capsys.readouterr().out
    assert "override" in out
    assert "6:00" in out


def test_log_delete_by_id_without_a_date(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "7h30m", "web"]) == 0
    entry_id = _logged_entry_ids()[0]
    capsys.readouterr()

    assert main(["log", "--delete", "--id", str(entry_id)]) == 0
    out = capsys.readouterr().out
    assert f"Removed logged 7:30 for 'web' on {day} (id {entry_id})." in out
    assert "day total" not in out

    assert main(["log", "--list"]) == 0
    assert "No logged entries." in capsys.readouterr().out
    assert main(["report", "--start", day]) == 0
    assert "No time tracked yet" in capsys.readouterr().out


def test_log_delete_by_day_with_one_entry(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "8h", "web"]) == 0
    entry_id = _logged_entry_ids()[0]
    capsys.readouterr()

    assert main(["log", day, "--delete"]) == 0
    out = capsys.readouterr().out
    assert f"Removed logged 8:00 for 'web' on {day} (id {entry_id})." in out

    assert main(["log", day, "--delete"]) == 1
    assert "no logged entries" in capsys.readouterr().err


def test_log_delete_away_and_override_entries(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "--vacay"]) == 0
    away_id = _logged_entry_ids()[0]
    capsys.readouterr()

    assert main(["log", "--delete", "--id", str(away_id)]) == 0
    assert f"Removed logged 8:00 vacation on {day} (id {away_id})." in (
        capsys.readouterr().out
    )

    assert main(["log", day, "6h", "design", "--replace"]) == 0
    override_id = _logged_entry_ids()[0]
    capsys.readouterr()

    assert main(["log", "--delete", "--id", str(override_id)]) == 0
    assert f"Removed overriding entry for {day} (id {override_id});" in (
        capsys.readouterr().out
    )


def test_log_delete_reports_ambiguous_and_invalid_targets(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "1h", "web"]) == 0
    assert main(["log", day, "30m", "design"]) == 0
    assert main(["log", _day(2), "2h", "docs"]) == 0
    ids = _logged_entry_ids()
    capsys.readouterr()

    assert main(["log", day, "--delete"]) == 1
    err = capsys.readouterr().err
    assert "has 2 logged entries" in err
    assert "specify --id" in err

    assert main(["log", "--delete"]) == 1
    assert "needs a DATE or --id" in capsys.readouterr().err

    assert main(["log", "--delete", "--id", "999"]) == 1
    assert "no logged entry with id 999" in capsys.readouterr().err

    assert main(["log", day, "--delete", "--id", str(ids[0])]) == 1
    assert "is not on" in capsys.readouterr().err

    assert main(["log", day, "--delete", "--id", str(ids[1])]) == 0
    assert f"(id {ids[1]})." in capsys.readouterr().out


def test_log_list_and_delete_reject_logging_options(capsys) -> None:
    day = _day(1)
    assert main(["log", day, "8h", "web"]) == 0
    entry_id = _logged_entry_ids()[0]
    capsys.readouterr()

    assert main(["log", day, "8h", "--list"]) == 1
    assert "--list cannot be combined" in capsys.readouterr().err

    assert main(["log", day, "8h", "--delete", "--id", str(entry_id)]) == 1
    assert "--delete cannot be combined" in capsys.readouterr().err

    assert main(["log", "--delete", "--id", str(entry_id), "--sick"]) == 1
    assert "--delete cannot be combined" in capsys.readouterr().err

    assert main(["log", day, "8h", "--id", str(entry_id)]) == 1
    assert "--id can only be used with --delete" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        main(["log", day, "8h", "--delete", "--replace"])
    assert "not allowed with argument" in capsys.readouterr().err

    assert main(["log", "--list", "--sick"]) == 1
    assert "--list cannot be combined" in capsys.readouterr().err

    assert main(["log"]) == 1
    assert "missing DATE" in capsys.readouterr().err


def test_corrupt_db_reports_clean_error(tmp_path, capsys) -> None:
    (tmp_path / "cli.db").write_bytes(b"this is not a sqlite database")
    assert main(["status"]) == 1
    err = capsys.readouterr().err
    assert "Database error" in err
    assert "Traceback" not in err

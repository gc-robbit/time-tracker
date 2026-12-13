"""Command-line interface for time-tracker."""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import date, datetime, time, timedelta

from .durations import (
    format_duration,
    format_hours,
    format_signed,
    format_wall_clock,
    parse_duration,
    parse_signed_duration,
    parse_time_of_day,
)
from .storage import ManualEntry, Storage, default_db_path
from .tracker import InvalidTransitionError, ProjectDay, Tracker
from .view import run_view, status_lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="time-tracker",
        description="Track working time against a configurable workday length.",
    )
    subparsers = parser.add_subparsers(dest="command")
    start = subparsers.add_parser("start", help="start tracking time")
    start.add_argument(
        "project",
        nargs="?",
        help="project to track time against (falls back to the configured default)",
    )
    start.add_argument(
        "--at",
        metavar="HH:MM",
        help="start at this local time today instead of now (e.g. 09:30)",
    )
    log = subparsers.add_parser(
        "log",
        help="record, list or remove logged time for a past day (or a day of leave)",
    )
    log.add_argument(
        "date",
        metavar="DATE",
        nargs="?",
        help="local date (YYYY-MM-DD, 'today' or 'yesterday')",
    )
    log.add_argument(
        "duration",
        nargs="?",
        metavar="DURATION",
        help="worked time, e.g. 7h30m (omit for --sick or --vacay)",
    )
    log.add_argument(
        "project",
        nargs="?",
        help="project to attribute the time to (falls back to the configured default)",
    )
    mode = log.add_mutually_exclusive_group()
    mode.add_argument(
        "--list",
        action="store_true",
        help="list logged manual entries (optionally limited to DATE)",
    )
    mode.add_argument(
        "--delete",
        action="store_true",
        help="remove a logged manual entry",
    )
    mode.add_argument(
        "--replace",
        action="store_true",
        help="replace all tracked and manual time for that day",
    )
    log.add_argument(
        "--id",
        type=int,
        metavar="ID",
        help="id of the logged entry to remove (with --delete; DATE is optional)",
    )
    leave = log.add_mutually_exclusive_group()
    leave.add_argument(
        "--sick",
        dest="away",
        action="store_const",
        const="sick",
        help="record a full day of sick leave",
    )
    leave.add_argument(
        "--vacay",
        dest="away",
        action="store_const",
        const="vacation",
        help="record a full day of vacation",
    )
    subparsers.add_parser(
        "pause",
        aliases=["lunch", "out"],
        help="pause the running session",
    )
    subparsers.add_parser(
        "continue",
        aliases=["resume", "back"],
        help="resume a paused session",
    )
    stop = subparsers.add_parser(
        "stop", help="stop the current session (optionally at a past time)"
    )
    stop.add_argument(
        "--at",
        metavar="TIME",
        help=(
            "stop at this local time instead of now (e.g. 17:30, "
            "'yesterday 17:30' or '2026-10-20 17:30')"
        ),
    )
    subparsers.add_parser("status", help="show current status (default)")
    watch = subparsers.add_parser(
        "watch", help="show a continuously updating status view"
    )
    watch.add_argument(
        "project",
        nargs="?",
        help="project to start when idle (falls back to the configured default)",
    )
    report = subparsers.add_parser(
        "report",
        help=(
            "show the global flex history for the current month by default "
            "(optionally broken down per project)"
        ),
    )
    report.add_argument("project", nargs="?", help="only report on this project")
    report.add_argument(
        "--all",
        action="store_true",
        help="report on all projects (by default only the global report is shown)",
    )
    report.add_argument(
        "--start",
        metavar="DATE",
        help="start date (YYYY-MM-DD, 'today' or 'yesterday')",
    )
    report.add_argument(
        "--end",
        metavar="DATE",
        help="end date (YYYY-MM-DD, 'today' or 'yesterday')",
    )
    report.add_argument(
        "--day",
        metavar="DATE",
        help=(
            "show a detailed view of one local day: its sessions, events and "
            "manual entries (YYYY-MM-DD, 'today' or 'yesterday')"
        ),
    )
    report.add_argument(
        "--range",
        dest="period",
        metavar="PERIOD",
        choices=(
            "this-month",
            "last-month",
            "this-week",
            "last-week",
            "this-year",
            "last-year",
        ),
        help=(
            "report on a predefined calendar range instead of --start/--end "
            "(this-month, last-month, this-week, last-week, this-year or "
            "last-year)"
        ),
    )
    config = subparsers.add_parser("config", help="show or set configuration")
    # Let signed durations such as '-2h' through as a positional value instead
    # of argparse treating them as unknown options.
    config._negative_number_matcher = re.compile(r"^-\d")
    config.add_argument(
        "name",
        nargs="?",
        choices=["workday", "default_project", "flex_buffer"],
        help="setting to change",
    )
    config.add_argument("value", nargs="?", help="new value, e.g. 8h or 6h30m")
    return parser


def _print_table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    all_rows = [headers, *rows]
    widths = [max(len(row[i]) for row in all_rows) for i in range(len(headers))]
    for index, row in enumerate(all_rows):
        cells = [
            cell.ljust(widths[i]) if i == 0 else cell.rjust(widths[i])
            for i, cell in enumerate(row)
        ]
        print("  ".join(cells))
        if index == 0:
            print("  ".join("-" * width for width in widths))


def _project_label(project: str) -> str:
    return project or "(unnamed)"


def _logged_entry_detail(entry: ManualEntry) -> str:
    if entry.kind:
        return f"{entry.kind} leave"
    return _project_label(entry.project or "")


def _print_logged_entries(entries: list[ManualEntry]) -> None:
    if not entries:
        print("No logged entries.")
        return
    rows = [
        (
            str(entry.id),
            entry.day.isoformat(),
            _logged_entry_detail(entry),
            format_duration(timedelta(minutes=entry.minutes)),
            "override" if entry.replaces else "",
        )
        for entry in entries
    ]
    _print_table(("ID", "Date", "Entry", "Time", "Note"), rows)


def _print_removed_logged_entry(entry: ManualEntry) -> None:
    if entry.replaces:
        print(
            f"Removed overriding entry for {entry.day.isoformat()} "
            f"(id {entry.id}); tracked time counts again."
        )
        return
    detail = f" {entry.kind}" if entry.kind else ""
    if not detail and entry.project:
        detail = f" for '{entry.project}'"
    print(
        f"Removed logged {format_duration(timedelta(minutes=entry.minutes))}{detail} "
        f"on {entry.day.isoformat()} (id {entry.id})."
    )


def _print_status(tracker: Tracker) -> None:
    print("\n".join(status_lines(tracker)))


def _print_project_days(days: list[ProjectDay]) -> None:
    rows = [(day.day.isoformat(), format_duration(day.worked)) for day in days]
    _print_table(("Date", "Worked"), rows)
    total = sum((day.worked for day in days), timedelta(0))
    print(f"Total: {format_duration(total)}")


def _in_range(day: date, start: date | None, end: date | None) -> bool:
    return (start is None or day >= start) and (end is None or day <= end)


def _range_label(start: date | None, end: date | None) -> str:
    if start is not None and end is not None:
        return f"between {start.isoformat()} and {end.isoformat()}"
    if start is not None:
        return f"on or after {start.isoformat()}"
    if end is not None:
        return f"on or before {end.isoformat()}"
    return "yet"


def _print_flex_section(
    tracker: Tracker, start: date | None = None, end: date | None = None
) -> None:
    print("Flex (global):")
    summaries = tracker.day_summaries()
    balance = tracker.flex_buffer()
    if start is not None:
        # Carry the balance from before the requested range into it.
        balance += sum(
            (summary.delta for summary in summaries if summary.day < start),
            timedelta(0),
        )
    if balance:
        print(f"Starting balance: {format_signed(balance)}")
    rows = []
    for summary in summaries:
        if not _in_range(summary.day, start, end):
            continue
        balance += summary.delta
        rows.append(
            (
                summary.day.isoformat(),
                format_duration(summary.worked),
                format_duration(summary.away),
                ", ".join(summary.away_kinds),
                format_duration(summary.target),
                format_signed(summary.delta),
                format_signed(balance),
            )
        )
    _print_table(
        ("Date", "Worked", "Away", "Away type", "Target", "Delta", "Balance"), rows
    )


def _print_report(
    tracker: Tracker,
    project: str | None = None,
    *,
    all_projects: bool = False,
    detail_day: date | None = None,
    start: date | None = None,
    end: date | None = None,
) -> None:
    if project is not None:
        project_days = {
            name: [day for day in days if _in_range(day.day, start, end)]
            for name, days in tracker.project_days().items()
        }
        project_days = {name: days for name, days in project_days.items() if days}
        days = project_days.get(project, [])
        if not days:
            suffix = " in that date range" if start or end else ""
            print(f"No time tracked for project '{project}'{suffix}.")
            return
        print(f"Project: {_project_label(project)}")
        _print_project_days(days)
        return

    project_days = {}
    if all_projects:
        project_days = {
            name: [day for day in days if _in_range(day.day, start, end)]
            for name, days in tracker.project_days().items()
        }
        project_days = {name: days for name, days in project_days.items() if days}

    summaries = tracker.day_summaries()
    if not summaries:
        if detail_day is not None:
            print(f"No time tracked on {detail_day.isoformat()}.")
        else:
            print(
                "No time tracked yet. "
                "Start a session with 'time-tracker start <project>'."
            )
        return
    if not any(_in_range(summary.day, start, end) for summary in summaries):
        print(f"No time tracked {_range_label(start, end)}.")
        return

    if all_projects:
        for index, (name, days) in enumerate(project_days.items()):
            if index:
                print()
            print(f"Project: {_project_label(name)}")
            _print_project_days(days)
        if project_days:
            print()
    _print_flex_section(tracker, start=start, end=end)


def _print_day_detail(tracker: Tracker, day: date) -> None:
    """Show the tracked sessions, events and manual entries behind one day."""
    sessions = tracker.sessions(day)
    print(f"Tracked sessions starting on {day.isoformat()}:")
    if sessions:
        rows = [
            (
                str(session.id),
                format_wall_clock(session.started),
                (
                    format_wall_clock(session.ended)
                    if session.ended is not None
                    else "now"
                ),
                _project_label(session.project),
                format_duration(session.worked),
            )
            for session in sessions
        ]
        _print_table(("ID", "Start", "End", "Project", "Worked"), rows)
        events = [event for session in sessions for event in session.events]
        print()
        print("Events for these sessions:")
        _print_table(
            ("ID", "Date", "Time", "Event", "Project"),
            [
                (
                    str(event.id),
                    event.ts.astimezone().date().isoformat(),
                    format_wall_clock(event.ts),
                    event.event_type,
                    event.project or "",
                )
                for event in events
            ],
        )
    else:
        print(f"No tracked sessions starting on {day.isoformat()}.")
    print()
    print(f"Manual entries on {day.isoformat()}:")
    _print_logged_entries(tracker.logged_entries(day))


def _run_config(args: argparse.Namespace, tracker: Tracker) -> None:
    if args.name is None:
        print(f"Workday target: {format_hours(tracker.target())}")
        print(f"Initial flex buffer: {format_signed(tracker.flex_buffer())}")
        default = tracker.default_project
        print(f"Default project: {default if default else '(not set)'}")
        return
    if args.value is None:
        raise ValueError(f"missing value for setting '{args.name}'")
    if args.name == "workday":
        minutes = int(parse_duration(args.value).total_seconds() // 60)
        if minutes <= 0:
            raise ValueError("workday target must be longer than zero")
        tracker.storage.set_setting("workday_minutes", str(minutes))
        print(f"Workday target set to {format_hours(timedelta(minutes=minutes))}.")
        return
    if args.name == "flex_buffer":
        minutes = int(parse_signed_duration(args.value).total_seconds() // 60)
        tracker.storage.set_setting("flex_buffer_minutes", str(minutes))
        print(
            f"Initial flex buffer set to {format_signed(timedelta(minutes=minutes))}."
        )
        return
    project = args.value.strip()
    if not project:
        raise ValueError("project name must not be empty")
    tracker.storage.set_setting("default_project", project)
    print(f"Default project set to '{project}'.")


def _resolve_project(tracker: Tracker, value: str | None) -> str | None:
    """Use the named project, falling back to the configured default."""
    return (value or "").strip() or tracker.default_project


def _local_moment(day: date, tod: time, label: str) -> datetime:
    """Combine a local date and time, resolving DST gaps and folds."""
    naive = datetime.combine(day, tod)
    first = naive.replace(fold=0).astimezone()
    second = naive.replace(fold=1).astimezone()
    # A skipped local time cannot round-trip back to the same wall clock.
    if first.replace(tzinfo=None) != naive or second.replace(tzinfo=None) != naive:
        raise ValueError(
            f"local time {label!r} does not exist on "
            f"{day.isoformat()} (local clocks skip it)"
        )
    return first


def _resolve_start_time(tracker: Tracker, value: str | None) -> datetime | None:
    """Turn a local time of day into an aware datetime for today.

    Ambiguous times (when clocks go back) resolve to their first occurrence.
    Times skipped by a local clock change (when clocks go forward) are rejected.
    """
    if value is None:
        return None
    parsed = parse_time_of_day(value)
    return _local_moment(tracker.now().astimezone().date(), parsed, value)


def _resolve_stop_time(tracker: Tracker, value: str | None) -> datetime | None:
    """Parse a local stop time, optionally with a past date.

    Accepts ``HH:MM[:SS]`` for today, ``yesterday HH:MM``/``today HH:MM``,
    or an ISO-style ``YYYY-MM-DD HH:MM`` (``T`` also works).
    """
    if value is None:
        return None

    text = value.strip()
    day_text: str | None = None
    time_text = text
    parts = text.split(maxsplit=1)
    if len(parts) == 2:
        day_text, time_text = parts
    elif "T" in text:
        day_text, time_text = text.split("T", 1)

    if not time_text:
        raise ValueError(
            f"invalid time {value!r} (expected e.g. 17:30 or 'yesterday 17:30')"
        )
    day = (
        _resolve_day(tracker, day_text)
        if day_text is not None
        else tracker.now().astimezone().date()
    )
    return _local_moment(day, parse_time_of_day(time_text), time_text)


def _resolve_day(tracker: Tracker, value: str) -> date:
    """Parse a past local date from ISO format or a relative alias."""
    text = value.strip().lower()
    today = tracker.now().astimezone().date()
    if text == "today":
        day = today
    elif text == "yesterday":
        day = today - timedelta(days=1)
    else:
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise ValueError(
                f"invalid date {value!r} (expected YYYY-MM-DD, 'today' or 'yesterday')"
            ) from None
    if day > today:
        raise ValueError("date must not be in the future")
    return day


def _resolve_period(today: date, period: str) -> tuple[date, date]:
    """Resolve a named calendar range to inclusive start and end dates."""
    if period == "this-month":
        return today.replace(day=1), today
    if period == "last-month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if period == "this-week":
        return today - timedelta(days=today.weekday()), today
    if period == "last-week":
        monday = today - timedelta(days=today.weekday())
        return monday - timedelta(days=7), monday - timedelta(days=1)
    if period == "this-year":
        return date(today.year, 1, 1), today
    if period == "last-year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    raise ValueError(f"invalid range {period!r}")


def _dispatch(args: argparse.Namespace, tracker: Tracker) -> None:
    command = args.command or "status"
    if command == "start":
        project = _resolve_project(tracker, args.project)
        if not project:
            raise ValueError(
                "no project given and no default project configured "
                "(use 'time-tracker start <project>' or set one with "
                "'time-tracker config default_project <name>')"
            )
        event = tracker.start(project, _resolve_start_time(tracker, args.at))
        if tracker.remember_default_project(project):
            print(f"Set '{project}' as the default project.")
        print(
            f"Started '{project}' at {format_wall_clock(event.ts)}. "
            "Run 'time-tracker stop' when you're done."
        )
    elif command in ("pause", "lunch", "out"):
        event = tracker.pause()
        session = tracker.current_session()
        worked = session.worked if session else timedelta(0)
        where = f" (project '{session.project}')" if session and session.project else ""
        print(
            f"Paused at {format_wall_clock(event.ts)}{where}. "
            f"Session worked so far: {format_duration(worked)}."
        )
    elif command in ("continue", "resume", "back"):
        event = tracker.resume()
        print(f"Resumed at {format_wall_clock(event.ts)}.")
    elif command == "stop":
        session = tracker.stop(_resolve_stop_time(tracker, args.at))
        ended = session.ended or tracker.now()
        wall_time = ended - session.started
        name = f" '{session.project}'" if session.project else ""
        print(
            f"Stopped at {format_wall_clock(ended)}. "
            f"Session{name} worked {format_duration(session.worked)} "
            f"(wall clock {format_duration(wall_time)})."
        )
    elif command == "config":
        _run_config(args, tracker)
    elif command == "log":
        if args.id is not None and not args.delete:
            raise ValueError("--id can only be used with --delete")
        if args.list:
            if (
                args.duration is not None
                or (args.project or "").strip()
                or args.away is not None
                or args.id is not None
            ):
                raise ValueError("--list cannot be combined with logging options")
            day = _resolve_day(tracker, args.date) if args.date else None
            _print_logged_entries(tracker.logged_entries(day))
            return
        if args.delete:
            if args.duration is not None or (args.project or "").strip():
                raise ValueError(
                    "--delete cannot be combined with a duration or project"
                )
            if args.away is not None:
                raise ValueError("--delete cannot be combined with --sick/--vacay")
            if args.id is not None:
                day = _resolve_day(tracker, args.date) if args.date else None
                entry = tracker.remove_logged_entry(args.id, day)
            elif args.date is not None:
                entry = tracker.remove_logged_day(_resolve_day(tracker, args.date))
            else:
                raise ValueError("--delete needs a DATE or --id N")
            _print_removed_logged_entry(entry)
            return
        if args.date is None:
            raise ValueError(
                "missing DATE (expected YYYY-MM-DD, 'today' or 'yesterday')"
            )
        day = _resolve_day(tracker, args.date)
        if args.away is not None:
            if args.duration is not None:
                raise ValueError("leave is always a full workday; omit the duration")
            if (args.project or "").strip():
                raise ValueError("away time cannot be attributed to a project")
            duration = tracker.target()
            project = None
            tracker.log_away_day(day, args.away, replace=args.replace)
        else:
            if args.duration is None:
                raise ValueError(
                    "missing duration (expected e.g. 7h30m, or use "
                    "--sick/--vacay for a full day of leave)"
                )
            duration = parse_duration(args.duration)
            project = _resolve_project(tracker, args.project)
            tracker.log_day(day, duration, project, replace=args.replace)
            if tracker.remember_default_project(project):
                print(f"Set '{project}' as the default project.")
        summary = next(
            (summary for summary in tracker.day_summaries() if summary.day == day),
            None,
        )
        total = "0:00"
        if summary is not None:
            if args.away is not None:
                total = (
                    f"{format_duration(summary.worked)} worked + "
                    f"{format_duration(summary.away)} away"
                )
            else:
                total = format_duration(summary.worked)
        if args.away is not None:
            detail = f" {args.away}"
        elif project:
            detail = f" for '{project}'"
        else:
            detail = ""
        if args.replace:
            print(
                f"Replaced all time on {day.isoformat()} with "
                f"{format_duration(duration)}{detail} (day total {total})."
            )
        else:
            print(
                f"Logged {format_duration(duration)}{detail} on "
                f"{day.isoformat()} (day total {total})."
            )
    elif command == "report":
        project = (args.project or "").strip() or None
        if project is not None and args.all:
            raise ValueError("cannot combine a project with --all")
        if args.period and (args.start or args.end):
            raise ValueError("cannot combine --range with --start/--end")
        if args.day and (args.start or args.end or args.period):
            raise ValueError("cannot combine --day with --start/--end/--range")
        if args.day and (project is not None or args.all):
            raise ValueError("cannot combine --day with a project or --all")
        if args.day:
            day = _resolve_day(tracker, args.day)
            _print_report(tracker, start=day, end=day, detail_day=day)
            print()
            _print_day_detail(tracker, day)
            return
        if args.period:
            today = tracker.now().astimezone().date()
            start, end = _resolve_period(today, args.period)
        else:
            start = _resolve_day(tracker, args.start) if args.start else None
            end = _resolve_day(tracker, args.end) if args.end else None
            if start is None and end is None:
                # With no explicit range, report on the current month to date.
                end = tracker.now().astimezone().date()
                start = end.replace(day=1)
        if start is not None and end is not None and start > end:
            raise ValueError("start date must not be after end date")
        _print_report(
            tracker,
            project,
            all_projects=args.all,
            start=start,
            end=end,
        )
    elif command == "watch":
        run_view(tracker, (args.project or "").strip() or None)
    else:
        _print_status(tracker)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:]) if argv is None else list(argv)
    if not argv:
        argv = ["status"]
    args = build_parser().parse_args(argv)
    try:
        with Storage() as storage:
            _dispatch(args, Tracker(storage))
    except (InvalidTransitionError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(
            f"Database error: {error} (db: {default_db_path()})",
            file=sys.stderr,
        )
        return 1
    return 0

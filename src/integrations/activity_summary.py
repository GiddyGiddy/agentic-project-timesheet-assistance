"""Per-day totals of captured sessions and their match to registered projects."""

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from src.database.activity import ActivityStore, Span
from src.graph.state import Project, Registry
from src.integrations.git_signals import repository_label

# A commit this close to captured work on the same project belongs to that work.
COMMIT_MARGIN = timedelta(minutes=15)

Interval = tuple[datetime, datetime]


def meeting_intervals(events: Iterable[dict]) -> list[Interval]:
    """Meetings with other attendees. Solo blocks, such as focus time, are not meetings."""
    intervals = []
    for event in events:
        if not event.get("attendee_count") or event.get("is_all_day"):
            continue
        try:
            start, end = (datetime.fromisoformat(event[key]) for key in ("start", "end"))
        except (KeyError, TypeError, ValueError):
            continue  # Other connectors may not provide comparable times.
        if start.tzinfo and end.tzinfo:
            intervals.append((start, end))
    return intervals


def _without(start: datetime, end: datetime, busy: list[Interval]) -> list[Interval]:
    pieces = [(start, end)] if start < end else []
    for busy_start, busy_end in busy:
        pieces = [
            part
            for low, high in pieces
            for part in ((low, min(high, busy_start)), (max(low, busy_end), high))
            if part[0] < part[1]
        ]
    return pieces


def match_project(label: str, registry: Registry) -> str | None:
    """Match by assigned name, then repository name, then keyword; ambiguity matches nothing."""
    name = label.casefold()
    if not name:
        return None

    def has_keyword(project: Project) -> bool:
        return any(
            re.search(rf"(?<![^\W_]){re.escape(keyword.casefold())}(?![^\W_])", name)
            for keyword in project.keywords if keyword.strip()
        )

    rules = (
        lambda project: name in (value.casefold() for value in project.workspaces),
        lambda project: name in (repository_label(value).casefold() for value in project.repositories),
        has_keyword,
    )
    for rule in rules:
        codes = [project.code for project in registry.projects if rule(project)]
        if codes:
            return codes[0] if len(codes) == 1 else None
    return None


def day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    return (
        datetime.combine(day, time.min, zone),
        datetime.combine(day + timedelta(days=1), time.min, zone),
    )


def collect_local_work(
    database_path: Path, registry: Registry, target_date: str, timezone: str,
    events: list[dict], commits: list[dict],
) -> list[dict]:
    """Measured time per project for a proposal; empty unless the user opted in.

    Only names matched to a project are returned, with meeting time removed.
    """
    if not database_path.is_file():
        return []
    start, end = day_bounds(date.fromisoformat(target_date), ZoneInfo(timezone))
    with ActivityStore(database_path) as store:
        if not store.preference("use_in_proposals"):
            return []
        spans = store.spans(start, end)
    meetings = meeting_intervals(events)
    pieces: dict[str, list[Span]] = defaultdict(list)
    for span in spans:
        code = match_project(span.label, registry)
        if code:
            pieces[code].extend(
                Span(span.app, span.label, low, high)
                for low, high in _without(max(span.start, start), min(span.end, end), meetings)
            )
    result = []
    for project in registry.projects:
        seconds: dict[tuple[str, str], float] = defaultdict(float)
        for piece in pieces.get(project.code, []):
            seconds[piece.app, piece.label] += (piece.end - piece.start).total_seconds()
        # Nearest quarter hour, halves up.
        hours = int(sum(seconds.values()) / 900 + 0.5) / 4
        if not hours:
            continue
        covered = [
            commit["commit"] for commit in commits
            if commit["project_code"] == project.code and any(
                piece.start - COMMIT_MARGIN
                <= datetime.fromisoformat(commit["at"])
                <= piece.end + COMMIT_MARGIN
                for piece in pieces[project.code]
            )
        ]
        result.append({
            "project_code": project.code,
            "measured_hours": hours,
            "worked_on": [
                {"application": application, "name": name, "minutes": round(total / 60)}
                for (application, name), total in sorted(
                    seconds.items(), key=lambda item: (-item[1], item[0])
                )
                if total >= 60
            ],
            "commits": covered,
        })
    return result


def summarize(
    spans: Iterable[Span], registry: Registry, day: date, zone: ZoneInfo
) -> dict:
    start, end = day_bounds(day, zone)
    seconds: dict[tuple[str, str], float] = defaultdict(float)
    for span in spans:
        overlap = (min(span.end, end) - max(span.start, start)).total_seconds()
        if overlap > 0:
            seconds[span.app, span.label] += overlap
    return {
        "total_minutes": round(sum(seconds.values()) / 60),
        "items": [
            {
                "application": application, "label": label, "minutes": round(total / 60),
                "project_code": match_project(label, registry),
            }
            for (application, label), total in sorted(
                seconds.items(), key=lambda item: (-item[1], item[0])
            )
            if total >= 60
        ],
    }

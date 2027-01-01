"""Per-day totals of captured sessions and their match to registered projects."""

import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from src.database.activity import Span
from src.graph.state import Project, Registry
from src.integrations.git_signals import repository_label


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

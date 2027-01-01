import json
import re
from datetime import datetime
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import AzureChatOpenAI
from pydantic import SecretStr

from config.settings import Settings
from src.graph.prompts import MAPPER_SYSTEM_PROMPT
from src.graph.state import Entry, MappedEntries, Registry, TimesheetState

# Durations written in evidence text, which the model would otherwise book as hours.
DURATION_TEXT = re.compile(
    r"\b\d+(?:[.,]\d+)?[\s-]*(?:h|hrs?|hours?|stunden?|std|mins?|minutes?|minuten|days?|tage?)\b",
    re.IGNORECASE,
)


def _redact_durations(value: Any) -> Any:
    if isinstance(value, str):
        return DURATION_TEXT.sub("[duration]", value)
    if isinstance(value, list):
        return [_redact_durations(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_durations(item) for key, item in value.items()}
    return value


def validate_entries(entries: list[dict], registry: Registry) -> list[Entry]:
    validated = [Entry.model_validate(entry) for entry in entries]
    codes = {project.code for project in registry.projects}
    unknown = {entry.project_code for entry in validated} - codes
    if unknown:
        raise ValueError(f"Unknown project codes: {', '.join(sorted(unknown))}")
    if sum(entry.hours for entry in validated) > 24:
        raise ValueError("Total hours for one day cannot exceed 24")
    return validated


def _during_meeting(committed_at: str, events: list[dict]) -> bool:
    at = datetime.fromisoformat(committed_at)
    for event in events:
        # Solo blocks, such as focus time, are not meetings.
        if not event.get("attendee_count") or event.get("is_all_day"):
            continue
        try:
            if datetime.fromisoformat(event["start"]) <= at <= datetime.fromisoformat(event["end"]):
                return True
        except (KeyError, TypeError, ValueError):
            continue  # Other connectors may not provide comparable times.
    return False


async def map_activities(
    state: TimesheetState, registry: Registry, settings: Settings
) -> dict:
    if not all(
        [settings.azure_openai_api_key, settings.azure_openai_endpoint,
         settings.azure_openai_deployment_name]
    ):
        raise ValueError("Azure OpenAI endpoint, deployment, and API key are required")
    model = AzureChatOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        azure_deployment=settings.azure_openai_deployment_name,
        api_version=settings.azure_openai_api_version,
        api_key=SecretStr(settings.azure_openai_api_key.get_secret_value()),
        temperature=0,
    )
    payload = {
        "date": state["target_date"],
        "projects": [project.model_dump() for project in registry.projects],
        "emails": _redact_durations(state["raw_emails"]),
        "events": _redact_durations(state["raw_events"]),
        "chats": _redact_durations(state["raw_chats"]),
        "commits": _redact_durations([
            {key: commit[key] for key in ("project_code", "repository", "at", "subject")}
            for commit in state.get("raw_commits", [])
            # The meeting already accounts for this time, so it cannot be booked twice.
            if not _during_meeting(commit["at"], state["raw_events"])
        ]),
    }
    result = await model.with_structured_output(
        MappedEntries, method="function_calling"
    ).ainvoke([
        SystemMessage(content=MAPPER_SYSTEM_PROMPT),
        HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
    ])
    validated = validate_entries(
        [entry.model_dump() for entry in result.entries], registry
    )
    return {"mapped_entries": [entry.model_dump() for entry in validated]}

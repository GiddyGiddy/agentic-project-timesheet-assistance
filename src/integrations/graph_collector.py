"""Read mail, calendar and chats from Microsoft Graph, without Work IQ or Copilot.

Records are built by the Work IQ collector, which already uses Graph paths. Only
the transport and paging differ: Graph pages fully, so no time window is split.
"""

import asyncio
import re
import ssl
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from src.integrations.workiq_collector import (
    MAX_REQUESTS, IncompleteCollectionError, WorkIQCollector, _parse_time, _query,
)

GRAPH_URL = "https://graph.microsoft.com/v1.0"
MAX_RETRIES = 3
MAX_WAIT_SECONDS = 60


class GraphError(ValueError):
    """A failure the user can act on, safe to show in the dashboard."""


def _http_client() -> httpx.AsyncClient:
    # The Windows certificate store covers networks that inspect TLS.
    return httpx.AsyncClient(verify=ssl.create_default_context(), timeout=30)


class GraphCollector(WorkIQCollector):
    service = "Microsoft Graph"
    chat_page_size = 50

    def __init__(
        self, token: Callable[[], Awaitable[str]], *,
        client_factory: Callable[[], httpx.AsyncClient] = _http_client,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_requests: int = MAX_REQUESTS,
    ):
        super().__init__(invoke=None, max_requests=max_requests)
        self.token = token
        self.client_factory = client_factory
        self.sleep = sleep

    async def collect(self, resource: str, substitutions: dict[str, str]) -> list[dict[str, Any]]:
        async with self.client_factory() as self.client:
            return await super().collect(resource, substitutions)

    async def check_access(self) -> None:
        """Read one item from each source, so a missing permission shows at sign-in."""
        async with self.client_factory() as self.client:
            for path, label in (
                ("/me/mailFolders/inbox/messages?$top=1&$select=id", "emails"),
                ("/me/calendars?$top=1&$select=id", "calendar events"),
                ("/me/chats?$top=1", "Teams chats"),
            ):
                await self._get(path, label)

    async def _get(self, path: str, label: str) -> dict[str, Any]:
        return await self._request(GRAPH_URL + path, label)

    async def _request(self, url: str, label: str) -> dict[str, Any]:
        # Page addresses come from the response; never send the token anywhere else.
        if not url.startswith(GRAPH_URL + "/"):
            raise GraphError(f"Microsoft Graph returned an unexpected page address for {label}")
        for attempt in range(MAX_RETRIES + 1):
            self.requests += 1
            if self.requests > self.max_requests:
                raise IncompleteCollectionError(
                    "Too many Microsoft Graph requests were needed; collection stopped"
                )
            headers = {"Authorization": f"Bearer {await self.token()}"}
            try:
                response = await self.client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise GraphError(
                    f"Could not reach Microsoft Graph for {label} ({type(exc).__name__})"
                ) from exc
            if response.status_code in (429, 503, 504) and attempt < MAX_RETRIES:
                wait = response.headers.get("retry-after", "")
                await self.sleep(min(int(wait) if wait.isdigit() else 2 ** attempt, MAX_WAIT_SECONDS))
                continue
            break
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 200 and isinstance(data, dict):
            return data
        raise GraphError(self._describe(response.status_code, data, label))

    @staticmethod
    def _describe(status: int, data: Any, label: str) -> str:
        if status == 401:
            return "Microsoft 365 sign-in expired or was rejected; sign in again"
        error = data.get("error") if isinstance(data, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        # Codes are safe to show; messages can quote mailbox content.
        suffix = f" ({code})" if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", code) else ""
        message = f"Microsoft Graph returned HTTP {status} for {label}{suffix}"
        if status == 403:
            message += (
                ". An administrator may need to approve Mail.Read, Calendars.Read and Chat.Read"
                " for this application."
            )
        return message

    async def _windowed(self, label, cap, start, end, fetch) -> list[dict[str, Any]]:
        page = await fetch(start, end)
        items = []
        while True:
            value = page.get("value")
            if not isinstance(value, list):
                raise GraphError(f"Microsoft Graph returned an unexpected {label} list")
            items.extend(value)
            if "@odata.nextLink" not in page:
                return items
            page = await self._request(page["@odata.nextLink"], label)

    async def _list_chats(self, start) -> list[dict[str, Any]]:
        # Graph does not support $select here, so page newest first and stop at the day.
        page = await self._get("/me/chats?" + _query({
            "$expand": "lastMessagePreview",
            "$orderby": "lastMessagePreview/createdDateTime desc",
            "$top": 50,
        }), "Teams chats")
        chats = []
        while True:
            value = page.get("value")
            if not isinstance(value, list):
                raise GraphError("Microsoft Graph returned an unexpected Teams chat list")
            for chat in value:
                latest = (chat.get("lastMessagePreview") or {}).get("createdDateTime")
                if not latest:
                    continue
                if _parse_time(latest) < start:
                    return chats
                chats.append(chat)
            if "@odata.nextLink" not in page:
                return chats
            page = await self._request(page["@odata.nextLink"], "Teams chats")

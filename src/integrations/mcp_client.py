import json
import os
import re
import ssl
import sys
import asyncio
import time
from collections.abc import Awaitable, Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values
from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.interceptors import MCPToolCallRequest, MCPToolCallResult
from mcp.types import CallToolResult
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT

from config.settings import Settings
from src.integrations.graph_collector import GraphCollector
from src.integrations.workiq_auth import WORKIQ_URL, get_graph_auth, get_workiq_auth
from src.integrations.workiq_collector import WorkIQCollector

TOOL_CACHE_SECONDS = 1200
M365_OPERATIONS = ("emails", "events", "chats")


_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _workiq_http_client(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers=headers,
        timeout=timeout if timeout is not None else httpx.Timeout(
            MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT,
        ),
        auth=auth,
        verify=ssl.create_default_context(),
    )


async def _check_workiq_error(
    request: MCPToolCallRequest,
    handler: Callable[[MCPToolCallRequest], Awaitable[MCPToolCallResult]],
) -> MCPToolCallResult:
    result = await handler(request)
    if isinstance(result, CallToolResult) and result.isError:
        details = []
        results = (result.structuredContent or {}).get("results")
        for item in results if isinstance(results, list) else []:
            if not isinstance(item, dict):
                continue
            status = item.get("statusCode")
            if isinstance(status, int):
                details.append(f"HTTP {status}")
            error = item.get("error")
            if isinstance(error, dict):
                error = error.get("error", error)
            code = error.get("code") if isinstance(error, dict) else item.get("errorCode")
            if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", code):
                details.append(code)
        if details:
            raise RuntimeError(f"Work IQ tool '{request.name}' failed ({', '.join(details)})")
    return result


async def _explain_tool_error(
    request: MCPToolCallRequest,
    handler: Callable[[MCPToolCallRequest], Awaitable[MCPToolCallResult]],
) -> MCPToolCallResult:
    result = await handler(request)
    if isinstance(result, CallToolResult) and result.isError:
        # GitLab puts only an error code in the text; the explanation is structured.
        error = (result.structuredContent or {}).get("error")
        if isinstance(error, dict) and isinstance(error.get("error_description"), str):
            raise ToolException(error["error_description"])
    return result


def _resolve_env(value: Any, env: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _resolve_env(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_env(item, env) for item in value]
    if isinstance(value, str):
        def substitute(match: re.Match[str]) -> str:
            name = match.group(1)
            if not env.get(name):
                raise ValueError(f"Missing environment variable referenced by MCP config: {name}")
            return env[name]
        return _ENV_REFERENCE.sub(substitute, value)
    return value


def _fill_arguments(value: Any, substitutions: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _fill_arguments(item, substitutions) for key, item in value.items()}
    if isinstance(value, list):
        return [_fill_arguments(item, substitutions) for item in value]
    if isinstance(value, str):
        for key, replacement in substitutions.items():
            value = value.replace("{" + key + "}", replacement)
        if re.search(r"\{[a-z_]+\}", value):
            raise ValueError("Unresolved MCP argument placeholder")
    return value


class MCPClient:
    def __init__(self, path: Path, *, settings: Settings | None = None):
        config = json.loads(path.read_text(encoding="utf-8"))
        settings = settings or Settings()
        dotenv = dotenv_values(".env") if settings.timesheet_data_dir is None else {}
        env = {key: value for key, value in dotenv.items() if value is not None}
        env.update(os.environ)
        if env.get("GITLAB_URL"):
            env["GITLAB_URL"] = env["GITLAB_URL"].rstrip("/")
        self.operations = config["operations"]
        self.m365_source = settings.m365_source
        self.workiq_servers = set()
        self.optional_servers = set()
        self.unavailable: dict[str, str] = {}
        self.servers = {}
        self._tool_cache: dict[str, tuple[float, list]] = {}
        # Shipped optional servers also apply to profiles seeded before they existed.
        bundled = json.loads(files("config").joinpath("mcp_servers.json").read_text(encoding="utf-8"))
        definitions = {
            name: server for name, server in bundled["servers"].items() if server.get("optional")
        }
        definitions.update(config["servers"])
        for name, definition in definitions.items():
            definition = dict(definition)
            optional = definition.pop("optional", False)
            try:
                resolved = _resolve_env(definition, env)
                # Optional servers carry personal tokens, so never send one unencrypted.
                if (optional and resolved.get("transport") == "http"
                        and not str(resolved.get("url", "")).startswith("https://")):
                    raise ValueError(f"MCP server '{name}' must use an https:// address")
                self.servers[name] = resolved
            except ValueError as exc:
                if not optional:
                    raise
                self.unavailable[name] = str(exc)
                continue
            if optional:
                self.optional_servers.add(name)
        for name, server in self.servers.items():
            auth = server.pop("auth_type", None)
            if auth == "workiq_browser":
                if server.get("url") != WORKIQ_URL or server.get("transport") != "http":
                    raise ValueError("Work IQ authentication requires the official HTTPS MCP endpoint")
                if any(key.lower() == "authorization" for key in server.get("headers", {})):
                    raise ValueError("Work IQ authorization header is managed by the sign-in flow")
                self.workiq_servers.add(name)
            elif auth is not None:
                raise ValueError(f"Unsupported MCP authentication type: {auth}")
        self.client = MultiServerMCPClient(self.servers, handle_tool_errors=False)

    async def tools(self, server: str):
        if server in self.unavailable:
            raise ValueError(self.unavailable[server])
        if server not in self.servers:
            raise ValueError(f"MCP server '{server}' is not configured")
        workiq = server in self.workiq_servers
        if not workiq and server not in self.optional_servers:
            return await self.client.get_tools(server_name=server)
        cached = self._tool_cache.get(server)
        if cached and time.monotonic() - cached[0] < TOOL_CACHE_SECONDS:
            return cached[1]
        connection = dict(self.servers[server])
        if workiq:
            token = await asyncio.to_thread(lambda: get_workiq_auth().token())
            connection["headers"] = {**connection.get("headers", {}), "Authorization": f"Bearer {token}"}
        if sys.platform == "win32" and connection.get("transport") == "http":
            connection["httpx_client_factory"] = _workiq_http_client
        client = MultiServerMCPClient(
            {server: connection}, handle_tool_errors=False,
            tool_interceptors=[_check_workiq_error if workiq else _explain_tool_error],
        )
        tools = await client.get_tools(server_name=server)
        self._tool_cache[server] = (time.monotonic(), tools)
        return tools

    def operation_disabled(self, operation: str) -> bool:
        # The Teams review message is sent through Work IQ; other sources are read-only.
        if operation == "send_review" and self.m365_source != "workiq":
            return True
        return bool(self.operations.get(operation, {}).get("disabled"))

    async def _execute(
        self, server: str, tool_name: str, args: dict[str, Any], label: str, structured: bool = False
    ) -> Any:
        tools = await self.tools(server)
        matches = [tool for tool in tools if tool.name == tool_name]
        if len(matches) != 1:
            raise ValueError(f"MCP tool for '{label}' was not found uniquely")
        if structured:
            result = await matches[0].ainvoke(
                {"type": "tool_call", "id": f"{label}-call", "name": tool_name, "args": args}
            )
            if isinstance(result, ToolMessage) and result.status == "error":
                raise RuntimeError(f"MCP operation '{label}' failed: {result.content}")
            artifact = getattr(result, "artifact", None)
            if isinstance(artifact, dict) and artifact.get("structured_content") is not None:
                return artifact["structured_content"]
        else:
            result = await matches[0].ainvoke(args)
        if isinstance(result, ToolMessage):
            if result.status == "error":
                raise RuntimeError(f"MCP operation '{label}' failed: {result.content}")
            result = result.content
        return result

    async def call_tool(self, server: str, tool_name: str, args: dict[str, Any]) -> Any:
        return await self._execute(server, tool_name, args, f"{server} {tool_name}")

    async def call(self, operation: str, substitutions: dict[str, str]) -> Any:
        # The chosen source overrides the MCP file, so existing profiles need no edits.
        if operation in M365_OPERATIONS and self.m365_source != "workiq":
            if self.m365_source == "none":
                return []
            collector = GraphCollector(
                lambda: asyncio.to_thread(lambda: get_graph_auth().token())
            )
            return await collector.collect(operation, substitutions)
        definition = self.operations.get(operation)
        if not definition or definition.get("disabled") or not definition.get("server"):
            raise ValueError(f"MCP operation '{operation}' is not configured")
        server = definition["server"]
        if server not in self.servers:
            raise ValueError(f"MCP server '{server}' is not configured")
        if definition.get("adapter"):
            if definition["adapter"] != "workiq_graph" or server not in self.workiq_servers:
                raise ValueError(f"MCP adapter for '{operation}' is not supported")
            collector = WorkIQCollector(
                lambda tool, args: self._execute(server, tool, args, operation, structured=True)
            )
            return await collector.collect(definition.get("resource", ""), substitutions)
        if not definition.get("tool"):
            raise ValueError(f"MCP operation '{operation}' is not configured")
        args = _fill_arguments(definition.get("arguments", {}), substitutions)
        return await self._execute(server, definition["tool"], args, operation)


def parse_records(result: Any, operation: str) -> list[dict[str, Any]]:
    if isinstance(result, str):
        result = json.loads(result)
        if isinstance(result, dict):
            result = [result]
    elif isinstance(result, list) and all(
        isinstance(block, dict) and block.get("type") == "text" and "text" in block
        for block in result
    ) and result:
        records = []
        for block in result:
            parsed = json.loads(block["text"])
            records.extend(parsed if isinstance(parsed, list) else [parsed])
        result = records
    if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
        raise ValueError(f"MCP operation '{operation}' must return a JSON array of objects")
    return result

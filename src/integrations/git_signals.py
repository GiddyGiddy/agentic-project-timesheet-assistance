"""Commit evidence from local clones and from the GitHub and GitLab MCP servers."""

import asyncio
import json
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta, timezone as utc_zone
from pathlib import PureWindowsPath
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from langchain_core.tools import ToolException

from src.graph.state import REMOTE_REPOSITORY, Registry

CallTool = Callable[[str, str, dict[str, Any]], Awaitable[Any]]

MAX_SUBJECT = 200
PAGE_SIZE = 100
MAX_PAGES = 5
MAX_BRANCHES = 100
MERGE_PREFIXES = ("Merge branch ", "Merge pull request ", "Merge remote-tracking branch ")

# Each commit is (sha, ISO 8601 author date, message).
Commit = tuple[str, str, str]


def _run_git(path: str, *args: str) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("git")
    if not executable:
        raise ValueError("Git is not installed or not on PATH")
    try:
        return subprocess.run(
            [executable, "-C", path, *args], capture_output=True, encoding="utf-8",
            errors="replace", timeout=60, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Git did not respond within 60 seconds") from None


def _local_commits(path: str, authors: list[str], since: datetime) -> list[Commit]:
    configured = _run_git(path, "config", "user.email").stdout.strip()
    wanted = {value.casefold() for value in (*authors, configured) if value}
    if not wanted:
        raise ValueError("Set git_authors in Projects or git config user.email")
    # --since filters on the commit date, which is never earlier than the author date
    # in normal use. The caller filters on the author date, so rebases do not move work.
    result = _run_git(
        path, "log", "--branches", "--remotes", "--ignore-missing", "--no-merges",
        "--no-show-signature", f"--since={since.isoformat()}",
        "--format=%H%x00%aI%x00%ae%x00%an%x00%s", "HEAD",
    )
    if result.returncode != 0:
        raise ValueError(
            "Not a readable Git repository; check the path and Git's safe.directory setting"
        )
    commits = []
    for line in result.stdout.split("\n"):
        if not line:
            continue
        sha, authored, email, name, subject = line.split("\0", 4)
        if email.casefold() in wanted or name.casefold() in wanted:
            commits.append((sha, authored, subject))
    return commits


def _decode(result: Any) -> Any:
    if isinstance(result, list) and all(
        isinstance(block, dict) and block.get("type") == "text" for block in result
    ) and result:
        result = "".join(block["text"] for block in result)
    return json.loads(result) if isinstance(result, str) else result


async def _numbered_pages(call: CallTool, server: str, tool: str, args: dict, size_key: str) -> list:
    items = []
    for page in range(1, MAX_PAGES + 1):
        batch = _decode(await call(server, tool, {**args, "page": page, size_key: PAGE_SIZE}))
        if not isinstance(batch, list):
            raise ValueError(f"Unexpected response from {server} {tool}")
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items
    raise ValueError(f"Too many results from {server} {tool}; name one branch with @branch")


def _limit_branches(branches: list[str]) -> list[str]:
    if len(branches) > MAX_BRANCHES:
        raise ValueError(f"More than {MAX_BRANCHES} branches; name one branch with @branch")
    return branches


async def _github_commits(
    call: CallTool, path: str, branch: str | None, authors: list[str], since: datetime
) -> list[Commit]:
    owner, repo = path.split("/")
    target = {"owner": owner, "repo": repo}
    if branch:
        branches = [branch]
    else:
        found = await _numbered_pages(call, "github", "list_branches", target, "perPage")
        # Branches pointing at the same commit have the same history.
        branches = _limit_branches(list({item["sha"]: item["name"] for item in found}.values()))
    since_utc = since.astimezone(utc_zone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    commits = []
    for name in branches:
        for author in authors:
            args = {**target, "sha": name, "author": author, "since": since_utc}
            for item in await _numbered_pages(call, "github", "list_commits", args, "perPage"):
                detail = item["commit"]
                commits.append((item["sha"], detail["author"]["date"], detail["message"]))
    return commits


async def _gitlab_commits(
    call: CallTool, path: str, branch: str | None, authors: list[str], since: datetime
) -> list[Commit]:
    if branch:
        branches = [branch]
    else:
        found = await _numbered_pages(call, "gitlab", "list_branches", {"id": path}, "per_page")
        branches = _limit_branches([
            item["name"] for item in found
            if datetime.fromisoformat(item["commit"]["committed_date"]) >= since
        ])
    commits = []
    for name in branches:
        for author in authors:
            args = {
                "project_id": path, "ref_name": name, "author": author,
                "since": since.isoformat(), "first": PAGE_SIZE,
            }
            for _ in range(MAX_PAGES):
                page = _decode(await call("gitlab", "list_commits", args))
                commits.extend(
                    (item["sha"], item["authoredDate"], item["title"]) for item in page["nodes"]
                )
                if not page["pageInfo"]["hasNextPage"]:
                    break
                args = {**args, "after": page["pageInfo"]["endCursor"]}
            else:
                raise ValueError("Too many commits from gitlab list_commits")
    return commits


def _failure_reason(error: BaseException) -> str:
    # MCP transports wrap failures in exception groups. Report the status or type only.
    if isinstance(error, BaseExceptionGroup):
        return _failure_reason(error.exceptions[0])
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, ToolException):
        # The server's own explanation, such as which token permission is missing.
        return str(error)[:300]
    return type(error).__name__


def repository_label(repository: str) -> str:
    """The folder or project name, without the host, owner or path."""
    remote = REMOTE_REPOSITORY.fullmatch(repository)
    if remote is None:
        return PureWindowsPath(repository).name or repository
    return remote["path"].rsplit("/", 1)[-1]


async def _repository_commits(
    call: CallTool, repository: str, authors: list[str], since: datetime
) -> tuple[str, list[Commit]]:
    remote = REMOTE_REPOSITORY.fullmatch(repository)
    label = repository_label(repository)
    try:
        if remote is None:
            return label, await asyncio.to_thread(_local_commits, repository, authors, since)
        if not authors:
            raise ValueError("Add your Git author emails or usernames in Projects (git_authors)")
        fetch = _github_commits if remote["host"] == "github" else _gitlab_commits
        return label, await fetch(call, remote["path"], remote["branch"], authors, since)
    except ValueError as exc:
        raise ValueError(f"Git collection failed for {label}: {exc}") from exc
    except Exception as exc:
        # Transport errors can carry request details, so report only their type.
        raise ValueError(
            f"Git collection failed for {label} ({_failure_reason(exc)}). "
            "Check the token, its permissions and the repository name."
        ) from exc


async def collect_commits(
    registry: Registry, call: CallTool, target_date: str, timezone: str
) -> list[dict[str, str]]:
    """Return the user's commits authored on one local day, tagged with their project.

    Any repository that cannot be read completely fails the whole collection.
    """
    day = date.fromisoformat(target_date)
    zone = ZoneInfo(timezone)
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    seen: set[str | tuple[datetime, str]] = set()
    records = []
    for project in registry.projects:
        for repository in project.repositories:
            label, commits = await _repository_commits(call, repository, registry.git_authors, start)
            for sha, authored, message in commits:
                at = datetime.fromisoformat(authored)
                subject = message.split("\n", 1)[0].strip()[:MAX_SUBJECT]
                # Rebased and cherry-picked copies keep the author time and subject.
                if (
                    not start <= at < end or subject.startswith(MERGE_PREFIXES)
                    or sha in seen or (at, subject) in seen
                ):
                    continue
                seen.update((sha, (at, subject)))
                records.append({
                    "project_code": project.code,
                    "repository": label,
                    "commit": sha,
                    "at": at.astimezone(zone).isoformat(timespec="seconds"),
                    "subject": subject,
                })
    return sorted(records, key=lambda record: record["at"])

import json
import shutil
import subprocess
import sys

import httpx
import pytest
from langchain_core.tools import ToolException
from langchain_mcp_adapters.interceptors import MCPToolCallRequest
from mcp.types import CallToolResult

from config.settings import Settings
from src.graph.state import Registry
from src.integrations import git_signals
from src.integrations.git_signals import collect_commits
from src.integrations.mcp_client import MCPClient, _explain_tool_error

DAY = "2026-11-15"
ZONE = "Europe/Berlin"


def make_registry(repositories, authors=("me@example.com",)):
    return Registry.model_validate({
        "projects": [{"code": "P1", "client": "Client", "repositories": repositories}],
        "git_authors": list(authors),
        "excel": {"sheet_name": "Timesheet", "header_row": 1,
                  "project_column": 1, "first_project_row": 2},
    })


def git(path, *args, env=None):
    subprocess.run(
        ["git", "-C", str(path), "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, env=env,
    )


@pytest.mark.skipif(not shutil.which("git"), reason="Git is required")
async def test_local_commits_use_author_day_author_and_all_branches(tmp_path, monkeypatch):
    repo = tmp_path / "acme-api"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "me@example.com")
    git(repo, "config", "user.name", "Me")

    def commit(message, authored, email="me@example.com", committed=None):
        monkeypatch.setenv("GIT_AUTHOR_DATE", authored)
        monkeypatch.setenv("GIT_COMMITTER_DATE", committed or authored)
        git(repo, "commit", "-q", "--allow-empty", "-m", message, f"--author=A <{email}>")

    commit("previous day", "2026-11-14T23:59:00+01:00")
    commit("start of day\n\nprivate body", "2026-11-15T00:00:00+01:00")
    commit("someone else", "2026-11-15T10:00:00+01:00", email="other@example.com")
    git(repo, "checkout", "-q", "-b", "feature")
    commit("rebased later", "2026-11-15T11:00:00+01:00", committed="2026-11-17T09:00:00+01:00")
    git(repo, "checkout", "-q", "main")
    commit("next day", "2026-11-16T00:00:00+01:00")

    records = await collect_commits(make_registry([str(repo)], authors=()), None, DAY, ZONE)

    assert [record["subject"] for record in records] == ["start of day", "rebased later"]
    assert records[0] == {
        "project_code": "P1", "repository": "acme-api", "commit": records[0]["commit"],
        "at": "2026-11-15T00:00:00+01:00", "subject": "start of day",
    }


async def test_github_reads_each_branch_head_once_and_drops_duplicates():
    calls = []

    async def call(server, tool, args):
        calls.append((server, tool, args))
        if tool == "list_branches":
            result = [{"name": "main", "sha": "a"}, {"name": "copy", "sha": "a"},
                      {"name": "feature", "sha": "b"}]
        else:
            result = [{"sha": "c1", "commit": {
                "message": "Add API\n\nbody", "author": {"date": "2026-11-15T09:00:00Z"},
            }}]
            if args["sha"] == "feature":
                result.append({"sha": "c2", "commit": {
                    "message": "Merge pull request #1", "author": {"date": "2026-11-15T10:00:00Z"},
                }})
        return [{"type": "text", "text": json.dumps(result)}]

    records = await collect_commits(make_registry(["github:acme/api"]), call, DAY, ZONE)

    assert [(r["commit"], r["subject"], r["at"]) for r in records] == [
        ("c1", "Add API", "2026-11-15T10:00:00+01:00")
    ]
    commit_calls = [args for _, tool, args in calls if tool == "list_commits"]
    assert [args["sha"] for args in commit_calls] == ["copy", "feature"]
    assert commit_calls[0]["since"] == "2026-11-14T23:00:00Z"
    assert commit_calls[0]["author"] == "me@example.com"


async def test_gitlab_skips_stale_branches_and_follows_cursor():
    calls = []

    async def call(server, tool, args):
        calls.append((tool, args))
        if tool == "list_branches":
            return json.dumps([
                {"name": "active", "commit": {"committed_date": "2026-11-15T12:00:00+01:00"}},
                {"name": "stale", "commit": {"committed_date": "2026-11-01T12:00:00+01:00"}},
            ])
        second = "after" in args
        return json.dumps({
            "pageInfo": {"hasNextPage": not second, "endCursor": "next"},
            "nodes": [{"sha": "g2" if second else "g1", "title": "Two" if second else "One",
                       "authoredDate": "2026-11-15T08:00:00+01:00"}],
        })

    records = await collect_commits(make_registry(["gitlab:group/sub/app"]), call, DAY, ZONE)

    assert [record["subject"] for record in records] == ["One", "Two"]
    assert records[0]["repository"] == "app"
    commit_calls = [args for tool, args in calls if tool == "list_commits"]
    assert [args["ref_name"] for args in commit_calls] == ["active", "active"]
    assert commit_calls[1]["after"] == "next"


async def test_named_branch_skips_listing_and_failures_stop_collection():
    async def call(server, tool, args):
        assert tool == "list_commits"
        raise RuntimeError("secret request detail")

    with pytest.raises(ValueError, match=r"failed for api \(RuntimeError\)") as caught:
        await collect_commits(make_registry(["github:acme/api@main"]), call, DAY, ZONE)
    assert "secret request detail" not in str(caught.value)
    with pytest.raises(ValueError, match="git_authors"):
        await collect_commits(make_registry(["github:acme/api"], authors=()), call, DAY, ZONE)


async def test_http_status_is_reported_from_wrapped_transport_errors():
    async def call(server, tool, args):
        request = httpx.Request("POST", "https://example.invalid/private-path")
        error = httpx.HTTPStatusError(
            "private detail", request=request, response=httpx.Response(401, request=request)
        )
        raise ExceptionGroup("wrapped", [ExceptionGroup("inner", [error])])

    with pytest.raises(ValueError, match=r"failed for api \(HTTP 401\)") as caught:
        await collect_commits(make_registry(["github:acme/api@main"]), call, DAY, ZONE)
    assert "private" not in str(caught.value)

    async def denied(server, tool, args):
        raise ToolException("Access denied: requires [Branch: Read].")

    with pytest.raises(ValueError, match=r"requires \[Branch: Read\]"):
        await collect_commits(make_registry(["github:acme/api@main"]), denied, DAY, ZONE)


async def test_missing_token_only_fails_git_collection(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    config = tmp_path / "mcp.json"
    # A profile seeded before the Git servers were shipped.
    config.write_text(json.dumps({"servers": {}, "operations": {}}), encoding="utf-8")
    client = MCPClient(config, settings=Settings(timesheet_data_dir=tmp_path))

    with pytest.raises(ValueError, match="GITHUB_TOKEN"):
        await collect_commits(make_registry(["github:acme/api"]), client.call_tool, DAY, ZONE)

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    client = MCPClient(config, settings=Settings(timesheet_data_dir=tmp_path))
    assert client.servers["github"]["headers"] == {"Authorization": "Bearer synthetic-token"}
    assert "optional" not in client.servers["github"]


async def test_gitlab_token_is_only_sent_to_a_named_https_server(tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "synthetic-token")
    monkeypatch.delenv("GITLAB_URL", raising=False)
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"servers": {}, "operations": {}}), encoding="utf-8")

    def client():
        return MCPClient(config, settings=Settings(timesheet_data_dir=tmp_path))

    assert "gitlab" not in client().servers
    assert "GITLAB_URL" in client().unavailable["gitlab"]
    monkeypatch.setenv("GITLAB_URL", "http://gitlab.example.com")
    assert "https://" in client().unavailable["gitlab"]
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.com/")
    assert client().servers["gitlab"]["url"] == "https://gitlab.example.com/api/v4/mcp"


async def test_gitlab_error_explanation_replaces_the_bare_code():
    response = CallToolResult(
        content=[], isError=True,
        structuredContent={"error": {"error": "insufficient_granular_scope",
                                     "error_description": "Access denied: [Branch: Read]."}},
    )

    async def handler(request):
        return response

    request = MCPToolCallRequest(name="list_branches", args={}, server_name="gitlab")
    with pytest.raises(ToolException, match=r"Branch: Read"):
        await _explain_tool_error(request, handler)


async def test_commits_are_read_through_a_real_mcp_connection(tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        'import json\n'
        'from mcp.server.fastmcp import FastMCP\n'
        'mcp = FastMCP("fake-github")\n'
        '@mcp.tool()\n'
        'def list_commits(owner: str, repo: str, sha: str, author: str, since: str,\n'
        '                 page: int, perPage: int) -> str:\n'
        '    return json.dumps([{"sha": "c1", "commit": {"message": "Over MCP",\n'
        '                        "author": {"date": "2026-11-15T09:00:00Z"}}}])\n'
        'mcp.run()\n',
        encoding="utf-8",
    )
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({
        "servers": {"github": {"transport": "stdio", "command": sys.executable, "args": [str(server)]}},
        "operations": {},
    }), encoding="utf-8")
    client = MCPClient(config, settings=Settings(timesheet_data_dir=tmp_path))

    records = await collect_commits(
        make_registry(["github:acme/api@main"]), client.call_tool, DAY, ZONE
    )

    assert [record["subject"] for record in records] == ["Over MCP"]


@pytest.mark.parametrize("repository", [
    "relative\\folder", "github:owner", "github:owner/repo/extra", "bitbucket:a/b",
])
def test_registry_rejects_unusable_repositories(repository):
    with pytest.raises(ValueError, match="absolute folder path"):
        make_registry([repository])


def test_registry_rejects_one_repository_in_two_projects():
    data = make_registry(["github:acme/api"]).model_dump()
    data["projects"].append({"code": "P2", "client": "Other", "repositories": ["github:Acme/API"]})
    with pytest.raises(ValueError, match="only one project"):
        Registry.model_validate(data)

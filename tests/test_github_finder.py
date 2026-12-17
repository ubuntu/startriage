"""Tests for startriage.sources.github.finder and auth."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from startriage.config import StarTriageConfig, UpdateFilter
from startriage.source import FetchMode, TaskFilterOptions
from startriage.sources.github.auth import (
    GitHubAuthError,
    GitHubRateLimitError,
    get_github_token,
    github_device_flow_login,
)
from startriage.sources.github.finder import _graphql, fetch_user_items
from startriage.sources.github.triage import find as github_find


class TestGetGitHubToken:
    @pytest.fixture(autouse=True)
    def _clear_token_env(self, monkeypatch):
        # Keep tests deterministic regardless of the runner's environment.
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def test_env_var_takes_priority(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "env_token")
        assert get_github_token() == "env_token"
        assert get_github_token(config_token="config_token") == "env_token"

    def test_gh_token_env_var(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "gh_env_token")
        assert get_github_token() == "gh_env_token"
        # GH_TOKEN takes precedence over GITHUB_TOKEN, matching the gh CLI.
        monkeypatch.setenv("GITHUB_TOKEN", "github_env_token")
        assert get_github_token() == "gh_env_token"

    def test_config_token_used_when_no_env(self):
        assert get_github_token(config_token="config_token") == "config_token"

    def test_config_token_gh_invokes_gh_cli(self):
        with patch("startriage.sources.github.auth._gh_auth_token", return_value="gh_token"):
            assert get_github_token(config_token="gh") == "gh_token"

    def test_none_when_no_sources_available(self):
        with patch("startriage.sources.github.auth._gh_auth_token", return_value=None):
            assert get_github_token() is None

    def test_gh_auth_token_with_gh_installed(self):
        with patch("startriage.sources.github.auth.shutil.which", return_value="/usr/bin/gh"):
            with patch(
                "startriage.sources.github.auth.subprocess.run",
                return_value=MagicMock(returncode=0, stdout="gh_cli_token\n"),
            ) as mock_run:
                result = get_github_token(config_token="gh")
                assert result == "gh_cli_token"
                mock_run.assert_called_once_with(
                    ["gh", "auth", "token"],
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_gh_auth_token_without_gh_installed(self):
        with patch("startriage.sources.github.auth.shutil.which", return_value=None):
            assert get_github_token(config_token="gh") is None


@pytest.mark.asyncio
class TestGraphQL:
    async def test_rate_limit_403_raises_custom_error(self):
        session = MagicMock()
        response = AsyncMock()
        response.status = 403
        response.text = AsyncMock(return_value=json.dumps({"message": "API rate limit exceeded for 1.2.3.4"}))
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)

        with pytest.raises(GitHubRateLimitError):
            await _graphql(session, "query {}", {})

    async def test_other_403_raises_runtime_error(self):
        session = MagicMock()
        response = AsyncMock()
        response.status = 403
        response.text = AsyncMock(return_value="Forbidden")
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)

        with pytest.raises(RuntimeError, match="HTTP 403"):
            await _graphql(session, "query {}", {})

    async def test_non_200_raises_runtime_error(self):
        session = MagicMock()
        response = AsyncMock()
        response.status = 500
        response.text = AsyncMock(return_value="Internal Server Error")
        session.post.return_value.__aenter__ = AsyncMock(return_value=response)
        session.post.return_value.__aexit__ = AsyncMock(return_value=False)

        with pytest.raises(RuntimeError, match="HTTP 500"):
            await _graphql(session, "query {}", {})


@pytest.mark.asyncio
class TestDeviceFlow:
    async def test_device_flow_success(self, monkeypatch):
        monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "test_client_id")

        device_code_resp = {
            "device_code": "dev123",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "interval": 1,
            "expires_in": 900,
        }
        token_resp = {"access_token": "gho_testtoken"}

        post_responses = [device_code_resp, token_resp]
        call_count = 0

        def _make_response(data):
            response = AsyncMock()
            response.json = AsyncMock(return_value=data)
            response.__aenter__ = AsyncMock(return_value=response)
            response.__aexit__ = AsyncMock(return_value=False)
            return response

        def mock_post(*args, **kwargs):
            nonlocal call_count
            response = _make_response(post_responses[call_count])
            call_count += 1
            return response

        session = AsyncMock()
        session.post = mock_post
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("aiohttp.ClientSession", return_value=session):
            with patch("startriage.sources.github.auth.webbrowser.open"):
                with patch("asyncio.sleep", new=AsyncMock()):
                    token = await github_device_flow_login()
                    assert token == "gho_testtoken"

    async def test_device_flow_polling(self, monkeypatch):
        monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "test_client_id")

        device_code_resp = {
            "device_code": "dev123",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "interval": 1,
            "expires_in": 900,
        }
        pending_resp = {"error": "authorization_pending"}
        token_resp = {"access_token": "gho_testtoken"}

        post_responses = [device_code_resp, pending_resp, token_resp]
        call_count = 0

        def _make_response(data):
            response = AsyncMock()
            response.json = AsyncMock(return_value=data)
            response.__aenter__ = AsyncMock(return_value=response)
            response.__aexit__ = AsyncMock(return_value=False)
            return response

        def mock_post(*args, **kwargs):
            nonlocal call_count
            response = _make_response(post_responses[call_count])
            call_count += 1
            return response

        session = AsyncMock()
        session.post = mock_post
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("aiohttp.ClientSession", return_value=session):
            with patch("startriage.sources.github.auth.webbrowser.open"):
                with patch("asyncio.sleep", new=AsyncMock()):
                    token = await github_device_flow_login()
                    assert token == "gho_testtoken"

    async def test_device_flow_expired(self, monkeypatch):
        monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "test_client_id")

        device_code_resp = {
            "device_code": "dev123",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "interval": 1,
            "expires_in": 900,
        }
        pending_resp = {"error": "authorization_pending"}
        expired_resp = {"error": "expired_token"}

        post_responses = [device_code_resp, pending_resp, expired_resp]
        call_count = 0

        def _make_response(data):
            response = AsyncMock()
            response.json = AsyncMock(return_value=data)
            response.__aenter__ = AsyncMock(return_value=response)
            response.__aexit__ = AsyncMock(return_value=False)
            return response

        def mock_post(*args, **kwargs):
            nonlocal call_count
            response = _make_response(post_responses[min(call_count, len(post_responses) - 1)])
            call_count += 1
            return response

        session = AsyncMock()
        session.post = mock_post
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("aiohttp.ClientSession", return_value=session):
            with patch("startriage.sources.github.auth.webbrowser.open"):
                with patch("asyncio.sleep", new=AsyncMock()):
                    with pytest.raises(RuntimeError, match="expired"):
                        await github_device_flow_login()

    async def test_device_flow_access_denied(self, monkeypatch):
        monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "test_client_id")

        device_code_resp = {
            "device_code": "dev123",
            "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "interval": 1,
            "expires_in": 900,
        }
        denied_resp = {"error": "access_denied"}

        post_responses = [device_code_resp, denied_resp]
        call_count = 0

        def _make_response(data):
            response = AsyncMock()
            response.json = AsyncMock(return_value=data)
            response.__aenter__ = AsyncMock(return_value=response)
            response.__aexit__ = AsyncMock(return_value=False)
            return response

        def mock_post(*args, **kwargs):
            nonlocal call_count
            response = _make_response(post_responses[call_count])
            call_count += 1
            return response

        session = AsyncMock()
        session.post = mock_post
        session.__aenter__ = AsyncMock(return_value=session)
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("aiohttp.ClientSession", return_value=session):
            with patch("startriage.sources.github.auth.webbrowser.open"):
                with patch("asyncio.sleep", new=AsyncMock()):
                    with pytest.raises(RuntimeError, match="denied"):
                        await github_device_flow_login()


def _gh_node(
    typename: str,
    repo: str,
    number: int,
    *,
    author: str = "other",
    comment_author: str | None = None,
    updated: str = "2026-09-28T12:00:00Z",
) -> dict:
    comments = [{"updatedAt": updated, "author": {"login": comment_author}}] if comment_author else []
    return {
        "__typename": typename,
        "number": number,
        "title": f"{typename} #{number}",
        "url": f"https://github.com/{repo}/issues/{number}",
        "state": "OPEN",
        "createdAt": "2026-09-20T00:00:00Z",
        "updatedAt": updated,
        "closedAt": None,
        "lastEditedAt": updated,
        "repository": {"nameWithOwner": repo, "url": f"https://github.com/{repo}"},
        "author": {"login": author},
        "labels": {"nodes": []},
        "assignees": {"nodes": []},
        "comments": {"nodes": comments},
        "timelineItems": {"nodes": []},
    }


@pytest.mark.asyncio
class TestNoTeamGitHub:
    async def test_no_team_triage_searches_involved_and_review_requested_and_filters_self(self, monkeypatch):
        start = datetime(2026, 9, 28, tzinfo=timezone.utc)
        end = datetime(2026, 9, 29, tzinfo=timezone.utc)
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")

        seen_queries: list[str] = []

        async def fake_graphql(_session, query, variables):
            if "viewer {" in query:
                return {"viewer": {"login": "alice"}}
            q = variables["q"]
            seen_queries.append(q)
            if "involves:@me" in q:
                return {
                    "search": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [
                            None,  # GraphQL search can yield null nodes for inaccessible items
                            _gh_node("Issue", "org/a", 1, author="alice"),  # ours -> dropped by theirs
                            _gh_node("Issue", "org/a", 2, author="bob"),
                            _gh_node("PullRequest", "org/b", 5, author="carol"),
                        ],
                    }
                }
            return {
                "search": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        _gh_node("PullRequest", "org/b", 5, author="carol"),  # duplicate -> deduplicated
                        _gh_node("PullRequest", "org/c", 7, author="dave"),
                    ],
                }
            }

        monkeypatch.setattr("startriage.sources.github.finder._graphql", fake_graphql)

        opts = TaskFilterOptions(
            team=None,
            start=start,
            end=end,
            recent_since=start,
            old_since=start,
            sources=frozenset(),
            update_filter=UpdateFilter.theirs,
        )
        triage = await github_find(StarTriageConfig(), opts, FetchMode.triage)
        assert triage.self_only is True
        assert triage.team_members == {"alice"}
        assert any("involves:@me" in q for q in seen_queries)
        assert any("review-requested:@me" in q for q in seen_queries)

        by_repo = {r.repo: ([p.number for p in r.prs], [i.number for i in r.issues]) for r in triage.results}
        # alice's own issue #1 filtered out as "ours"; PR #5 deduplicated across queries
        assert by_repo == {"org/a": ([], [2]), "org/b": ([5], []), "org/c": ([7], [])}

    async def test_no_team_todo_queries_assigned_and_review_requested(self, monkeypatch):
        seen_queries: list[str] = []

        async def fake_graphql(_session, query, variables):
            if "viewer {" in query:
                return {"viewer": {"login": "alice"}}
            seen_queries.append(variables["q"])
            if "assignee:@me" in variables["q"]:
                nodes = [_gh_node("Issue", "org/a", 10, author="bob")]
            else:
                nodes = [_gh_node("PullRequest", "org/b", 20, author="carol")]
            return {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}

        monkeypatch.setattr("startriage.sources.github.finder._graphql", fake_graphql)
        login, results = await fetch_user_items(MagicMock(), FetchMode.todo, None, None)
        assert login == "alice"
        assert seen_queries == ["is:open assignee:@me", "is:open is:pr review-requested:@me"]
        assert {r.repo for r in results} == {"org/a", "org/b"}

    async def test_no_team_github_without_token_raises_auth_error(self, monkeypatch):
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        start = datetime(2026, 9, 28, tzinfo=timezone.utc)
        opts = TaskFilterOptions(
            team=None,
            start=start,
            end=start,
            recent_since=start,
            old_since=start,
            sources=frozenset(),
        )
        with pytest.raises(GitHubAuthError, match="startriage login github"):
            await github_find(StarTriageConfig(), opts, FetchMode.triage)

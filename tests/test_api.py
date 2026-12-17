"""Tests for the library entry points and structured (to_dict/JSON) results."""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from startriage.config import load_config
from startriage.output import FailedTriageResult, OutputConfig, OutputFormat, TriageResult, json_default
from startriage.report import print_fetch_errors, triage
from startriage.source import FetchMode, TriageSource
from startriage.sources.discourse.finder import DiscourseFinder
from startriage.sources.discourse.models import DiscoursePost, DiscourseTopic
from startriage.sources.discourse.triage import PostStatus, _topic_activity
from startriage.sources.github.models import Issue, RepoResult
from startriage.sources.github.triage import GithubTriage
from startriage.sources.launchpad.finder import LaunchpadAuthError, _NoAuthorization
from startriage.sources.proposed.models import MigrationExcuse, ProposedMigrationData
from startriage.sources.proposed.triage import ProposedMigrationTriage
from startriage.triage import (
    build_filter,
    fetch,
    format_login_hint,
    unauthenticated_sources,
)

START = datetime(2026, 9, 28, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def _proposed() -> ProposedMigrationTriage:
    excuse = MigrationExcuse("pkg", "1.0", "1.1", START, reasons=["autopkgtest"], bugs=[123])
    return ProposedMigrationTriage(data=ProposedMigrationData(START, [excuse]), teams=["ubuntu-server"])


def _source(name: str, result: TriageResult | Exception) -> TriageSource:
    async def find(config, opts, mode):
        if isinstance(result, Exception):
            raise result
        return result

    return TriageSource(name=name, find=find)


@pytest.fixture
def config(tmp_path):
    return load_config(tmp_path / "nonexistent.toml")


def test_build_filter(config):
    opts = build_filter(config, interval="2026-09-28", sources="proposed,github")
    assert opts.team is None
    assert (opts.start, opts.end) == (START, END)
    assert {s.name for s in opts.sources} == {"proposed", "github"}


def test_build_filter_no_team_uses_logged_in_sources(config, tmp_path, monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    creds = tmp_path / "lp_creds"
    config.general = config.general.model_copy(update={"lp_credentials_file": creds, "github_token": None})

    # Neither logged in: empty source set + hint lists both commands
    opts = build_filter(config, interval="2026-09-28")
    assert opts.team is None
    assert opts.sources == frozenset()
    missing = unauthenticated_sources(config, opts)
    assert [s.name for s in missing] == ["launchpad", "github"]
    hint = format_login_hint(missing, none_logged_in=True)
    assert "startriage login launchpad" in hint
    assert "startriage login github" in hint
    assert "startriage init" in hint

    # Launchpad logged in, GitHub not: only launchpad selected, github hinted
    creds.write_text("oauth-token")
    opts = build_filter(config, interval="2026-09-28")
    assert {s.name for s in opts.sources} == {"launchpad"}
    missing = unauthenticated_sources(config, opts)
    assert [s.name for s in missing] == ["github"]
    assert "startriage login github" in format_login_hint(missing)

    # Both logged in: both selected, no missing hint
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")
    opts = build_filter(config, interval="2026-09-28")
    assert {s.name for s in opts.sources} == {"launchpad", "github"}
    assert unauthenticated_sources(config, opts) == []


def test_build_filter_explicit_team(config):
    opts = build_filter(config, team="ubuntu-server", interval="2026-09-28")
    assert opts.team == "ubuntu-server"
    assert len(opts.sources) == 4


def test_build_filter_exclusive(config):
    with pytest.raises(ValueError):
        build_filter(config, interval="2026-09-28", triage_day="monday")


def test_build_filter_packages_only(config):
    opts = build_filter(config, interval="2026-09-28", packages=["systemd, openssh", "systemd"])
    assert opts.team is None
    assert opts.packages == ("systemd", "openssh")
    assert opts.extra_packages == ()
    assert {s.name for s in opts.sources} == {"launchpad"}


def test_build_filter_extra_packages(config, tmp_path, monkeypatch):
    opts = build_filter(
        config, team="ubuntu-server", interval="2026-09-28", extra_packages=["apparmor,linux"]
    )
    assert opts.team == "ubuntu-server"
    assert opts.packages == ()
    assert opts.extra_packages == ("apparmor", "linux")
    assert len(opts.sources) == 4

    # Without a team and with only GitHub logged in, --extra-package still includes Launchpad.
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")
    config.general = config.general.model_copy(update={"lp_credentials_file": tmp_path / "missing"})
    opts_no_team = build_filter(config, interval="2026-09-28", extra_packages=["apparmor"])
    assert {s.name for s in opts_no_team.sources} == {"github", "launchpad"}


def test_build_filter_unknown_source_raises(config):
    from startriage.config import ConfigError

    with pytest.raises(ConfigError, match="Unknown source"):
        build_filter(config, interval="2026-09-28", sources="launchpad,bogus")


def test_build_filter_packages_and_extra_exclusive(config):
    with pytest.raises(ValueError):
        build_filter(config, interval="2026-09-28", packages=["a"], extra_packages=["b"])


@pytest.mark.asyncio
async def test_fetch_captures_errors(config):
    ok = _proposed()
    opts = build_filter(config, interval="2026-09-28")
    opts = replace(opts, sources=frozenset({_source("ok", ok), _source("bad", KeyError("x"))}))

    seen = []

    async def on_result(source, result):
        seen.append(source)

    results = await fetch(config, opts, FetchMode.triage, on_result=on_result)

    assert sorted(seen) == ["bad", "ok"]
    assert results["ok"] is ok
    assert isinstance(results["bad"], FailedTriageResult)
    assert await results["bad"].to_dict() == {"error": "KeyError: 'x'"}


@pytest.mark.asyncio
async def test_error_reported_before_others_finish(config, capsys):
    async def slow(config, opts, mode):
        await asyncio.sleep(0.01)
        # the failed source is reported already
        assert "Error fetching 'bad': KeyError: 'x'\n" in capsys.readouterr().err
        return _proposed()

    opts = build_filter(config, interval="2026-09-28")
    sources = {TriageSource(name="proposed", find=slow), _source("bad", KeyError("x"))}
    opts = replace(opts, sources=frozenset(sources))

    results = await triage(config, opts, OutputConfig(fmt=OutputFormat.JSON, out=io.StringIO()))

    assert results["proposed"].error is None
    assert print_fetch_errors(results)
    assert "Traceback of fetching 'bad'" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_render_json(config):
    opts = build_filter(config, interval="2026-09-28")
    opts = replace(opts, sources=frozenset({_source("proposed", _proposed())}))
    out = io.StringIO()

    await triage(config, opts, OutputConfig(fmt=OutputFormat.JSON, out=out))

    data = json.loads(out.getvalue())
    excuse = data["proposed"]["excuses"][0]
    assert excuse["package"] == "pkg"
    assert excuse["in_proposed_since"] == START.isoformat()
    assert excuse["bugs"] == [123]


@pytest.mark.asyncio
async def test_github_to_dict():
    issue = Issue(
        1, "title", "https://github.com/o/r/issues/1", "https://github.com/o/r", START, START, "open"
    )
    triage = GithubTriage(start=START.date(), end=END.date(), results=[RepoResult("o/r", issues=[issue])])

    data = json.loads(json.dumps(await triage.to_dict(), default=json_default))

    assert data["repos"][0]["issues"][0]["html_url"] == issue.html_url
    assert data["start"] == "2026-09-28"


def test_topic_activity_tree():
    topic = DiscourseTopic({"id": 7, "title": "T", "category_id": 1})
    before = "2026-09-01T00:00:00Z"
    during = "2026-09-28T12:00:00Z"
    topic.add_post(
        DiscoursePost({"id": 1, "post_number": 1, "raw": "main", "created_at": before, "updated_at": before})
    )
    topic.add_post(
        DiscoursePost(
            {
                "id": 2,
                "post_number": 2,
                "raw": "reply",
                "username": "u",
                "created_at": during,
                "updated_at": during,
            }
        )
    )
    finder = DiscourseFinder("https://example.com")

    assert _topic_activity(finder, topic, START, START.replace(day=27), is_triage=False) is None

    activity = _topic_activity(finder, topic, START, END, is_triage=False)
    assert activity is not None
    data = activity.to_dict()
    assert data["url"] == "https://example.com/t/7"
    assert data["status"] == PostStatus.UNCHANGED
    assert [t["content"] for t in data["threads"]] == ["reply"]
    assert data["threads"][0]["status"] == "new"


def test_launchpad_noninteractive_auth():
    engine = _NoAuthorization("production", consumer_name="startriage")
    with pytest.raises(LaunchpadAuthError, match="startriage login launchpad"):
        engine.make_end_user_authorize_token(None, "token")

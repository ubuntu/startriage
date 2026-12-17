"""Tests for Launchpad last-activity attribution."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast

import pytest
from launchpadlib.launchpad import Launchpad

from startriage.config import LPSubscription, TeamConfig
from startriage.source import FetchMode, TaskFilterOptions
from startriage.sources.launchpad.finder import (
    ACTIONABLE_BUG_STATUSES,
    _fetch_last_activity,
    _resolve_package_targets,
    _search_triage_tasks,
    _wanted,
    fetch_bugs,
)
from startriage.sources.launchpad.triage import find as lp_find

D0, D1, D2 = (datetime(2026, 10, day, tzinfo=timezone.utc) for day in (1, 2, 3))
FIXED = "This bug was fixed in the package cacti - 1.2.31+ds1-3ubuntu2\n\n---------------\ncacti (...) ..."
EXPIRED = "[Expired for cacti (Ubuntu) because there has been no activity for 60 days.]"
CONFIRMED = "Status changed to 'Confirmed' because the bug affects multiple users."


def _link(name):
    return f"https://api.launchpad.net/devel/~{name}"


def _msg(dt, by, content=""):
    return SimpleNamespace(date_created=dt, owner_link=_link(by), content=content)


def _act(dt, by, whatchanged="cacti (Ubuntu): status", newvalue="In Progress"):
    return SimpleNamespace(datechanged=dt, person_link=_link(by), whatchanged=whatchanged, newvalue=newvalue)


def _task(messages, activity):
    return SimpleNamespace(bug=SimpleNamespace(messages=messages, activity=activity))


@pytest.mark.parametrize(
    "messages, activity, expected",
    [
        ([_msg(D1, "member")], [_act(D2, "stranger")], (D2, False)),
        ([_msg(D1, "stranger")], [_act(D2, "member")], (D2, True)),
        # janitor closing after an upload: the member's earlier change is the last relevant one
        (
            [_msg(D0, "stranger"), _msg(D2, "janitor", FIXED)],
            [_act(D1, "member"), _act(D2, "janitor", newvalue="Fix Released")],
            (D1, True),
        ),
        ([_msg(D2, "janitor", FIXED)], [_act(D2, "janitor", newvalue="Fix Released")], (None, False)),
        ([_msg(D2, "janitor", EXPIRED)], [_act(D2, "janitor", newvalue="Expired")], (None, False)),
        # other janitor events still count, e.g. confirming a bug that affects multiple users
        ([_msg(D2, "janitor", CONFIRMED)], [_act(D2, "janitor", newvalue="Confirmed")], (D2, False)),
        ([_msg(D2, "janitor", "something else")], [], (D2, False)),
        ([], [_act(D2, "janitor", newvalue="Triaged")], (D2, False)),
        (
            [_msg(D1, "stranger")],
            [_act(D2, "janitor", "merge proposal linked", "lp:~x/+merge/1")],
            (D1, False),
        ),
        (
            [_msg(D1, "stranger")],
            [_act(D2, "janitor", "merge proposal unlinked", "lp:~x/+merge/1")],
            (D1, False),
        ),
        ([], [_act(D2, "janitor", "merge proposal unlinked", "lp:~x/+merge/1")], (None, False)),
    ],
)
def test_last_activity(messages, activity, expected):
    assert _fetch_last_activity(_task(messages, activity), {_link("member")}) == expected


def test_triage_omits_bug_with_only_ignored_activity():
    bug_link = "https://api.launchpad.net/devel/bugs/2171094"
    lp_task = SimpleNamespace(
        bug_link=bug_link,
        target_link="https://api.launchpad.net/devel/ubuntu/+source/openssh",
        bug=SimpleNamespace(messages=[], activity=[_act(D2, "janitor", "merge proposal unlinked")]),
    )
    lp = SimpleNamespace(
        distributions={
            "Ubuntu": SimpleNamespace(series_collection=[], searchTasks=lambda **kwargs: [lp_task])
        },
        people={"ubuntu-server": SimpleNamespace(participants=[])},
    )
    task_filter = TaskFilterOptions(
        team="ubuntu-server",
        start=D1,
        end=D2,
        recent_since=D1,
        old_since=D0,
        sources=frozenset(),
        show_expiration=False,
    )

    result = fetch_bugs(
        cast(Launchpad, lp),
        TeamConfig(lp_team="ubuntu-server", lp_todo_tag="server-todo"),
        task_filter,
        FetchMode.triage,
        update_filter=None,
    )

    assert result.tasks == []


@pytest.mark.parametrize(
    "src, tags, direct, expected",
    [
        ("linux", ["apparmor"], False, True),
        ("linux", ["kernel"], False, False),
        ("linux", ["kernel"], True, True),
        ("openssh", [], False, True),
        ("ignored", ["apparmor"], True, False),
    ],
)
def test_package_tag_filter(src, tags, direct, expected):
    team = TeamConfig(
        lp_team="t",
        lp_todo_tag="todo",
        lp_ignore_packages=["ignored"],
        lp_package_tags={"linux": ["apparmor", "aa"]},
    )
    lp_task = SimpleNamespace(bug=SimpleNamespace(tags=tags))
    assert _wanted(team, src, lp_task, direct) is expected


def _fake_lp_task(bug_num: int, src: str, *, tags: list[str] | None = None, by: str = "stranger", dt=D1):
    return SimpleNamespace(
        bug_link=f"https://api.launchpad.net/devel/bugs/{bug_num}",
        target_link=f"https://api.launchpad.net/devel/ubuntu/+source/{src}",
        title=f"Bug #{bug_num} in {src} (Ubuntu): title {bug_num}",
        status="New",
        importance="Undecided",
        assignee_link=None,
        bug=SimpleNamespace(
            tags=tags or [],
            date_last_updated=dt,
            messages=[_msg(dt, by)],
            activity=[],
        ),
        __str__=lambda self: f"https://api.launchpad.net/devel/ubuntu/+source/{src}/+bug/{bug_num}",
    )


def test_triage_search_combines_subscriptions_and_packages():
    seen_calls: list[tuple[str, dict]] = []

    def src_pkg(label, tasks):
        def search(**kwargs):
            seen_calls.append((label, kwargs))
            return tasks

        return SimpleNamespace(searchTasks=search)

    def distro_search(**kwargs):
        if "structural_subscriber" in kwargs:
            return [_fake_lp_task(1, "openssh")]
        if "bug_subscriber" in kwargs:
            return [_fake_lp_task(2, "nginx")]
        raise AssertionError(f"unexpected distro search: {kwargs}")

    def packages(pkgs):
        return lambda *, name: pkgs.get(name)

    series = SimpleNamespace(
        name="resolute",
        active=True,
        searchTasks=lambda **kwargs: [],
        getSourcePackage=packages({"linux": src_pkg("resolute/linux", [_fake_lp_task(4, "linux")])}),
    )
    distro = SimpleNamespace(
        name="ubuntu",
        series_collection=[series, SimpleNamespace(active=False)],
        searchTasks=distro_search,
        getSourcePackage=packages(
            {
                "linux": src_pkg("ubuntu/linux", [_fake_lp_task(3, "linux")]),
                "apparmor": src_pkg("ubuntu/apparmor", []),
            }
        ),
    )

    cfg = TeamConfig(
        lp_team="t",
        lp_subscriptions=[LPSubscription.packages, LPSubscription.bugs],
        lp_packages=["linux", "apparmor"],
        lp_package_tags={"linux": ["apparmor"]},
    )
    resolved = _resolve_package_targets(distro, cfg.lp_packages)
    tasks, direct = _search_triage_tasks(distro, "team", cfg, resolved, status=["New"])

    assert {k[0].rsplit("/", 1)[-1] for k in tasks} == {"1", "2", "3", "4"}
    assert {k[0].rsplit("/", 1)[-1] for k in direct} == {"2"}
    # lp_package_tags pushed down to Launchpad searchTasks for linux, untouched for apparmor
    linux_calls = [kw for lbl, kw in seen_calls if lbl.endswith("/linux")]
    assert len(linux_calls) == 2
    assert all(kw["tags"] == ["apparmor"] and kw["tags_combinator"] == "Any" for kw in linux_calls)
    apparmor_calls = [kw for lbl, kw in seen_calls if lbl.endswith("/apparmor")]
    assert apparmor_calls == [{"status": ["New"]}]


def test_package_search_only_skips_subscriptions_and_caches_resolution():
    lookup_counts: dict[str, int] = {}

    def no_team_search(**kwargs):
        raise AssertionError("team subscriptions must not be searched")

    def make_get_source(target_name, pkgs):
        def get_source_package(*, name):
            lookup_counts[f"{target_name}:{name}"] = lookup_counts.get(f"{target_name}:{name}", 0) + 1
            return pkgs.get(name)

        return get_source_package

    t1 = _fake_lp_task(10, "linux", by="me")
    t2 = _fake_lp_task(11, "linux", by="stranger")
    src = SimpleNamespace(searchTasks=lambda **kwargs: [t1, t2])
    series = SimpleNamespace(
        name="resolute",
        active=True,
        searchTasks=no_team_search,
        getSourcePackage=make_get_source("resolute", {"linux": src}),
    )
    distro = SimpleNamespace(
        name="ubuntu",
        series_collection=[series],
        searchTasks=no_team_search,
        getSourcePackage=make_get_source("ubuntu", {"linux": src}),
        getSeries=lambda *, name_or_version: SimpleNamespace(getPackageUploads=lambda **kwargs: []),
    )
    lp = SimpleNamespace(
        distributions={"Ubuntu": distro},
        people={},
        me=SimpleNamespace(self_link=_link("me")),
    )
    task_filter = TaskFilterOptions(
        team="adhoc",
        start=D0,
        end=D2,
        recent_since=D1,
        old_since=D0,
        sources=frozenset(),
        show_expiration=True,
    )

    result = fetch_bugs(
        cast(Launchpad, lp),
        TeamConfig(lp_subscriptions=[], lp_packages=["linux", "missing-pkg"]),
        task_filter,
        FetchMode.triage,
        update_filter="theirs",
    )

    # lp.me used for "ours": bug 10 (by "me") filtered out, bug 11 kept
    assert [t.number for t in result.tasks] == ["11"]
    # getSourcePackage resolved once despite main + 2 expiring windows
    assert lookup_counts["ubuntu:linux"] == 1
    assert lookup_counts["resolute:linux"] == 1
    # missing package skipped on series once distro lookup returned None
    assert lookup_counts["ubuntu:missing-pkg"] == 1
    assert "resolute:missing-pkg" not in lookup_counts


def test_tagless_todo_uses_actionable_statuses_and_lp_me():
    seen_kwargs: list[dict] = []
    t1 = _fake_lp_task(20, "openssh", by="stranger")

    def distro_search(**kwargs):
        seen_kwargs.append(kwargs)
        return [t1] if "structural_subscriber" in kwargs else []

    me = SimpleNamespace(self_link=_link("me"), name="me")
    lp = SimpleNamespace(
        distributions={
            "Ubuntu": SimpleNamespace(
                name="ubuntu",
                series_collection=[],
                searchTasks=distro_search,
                getSeries=lambda *, name_or_version: SimpleNamespace(getPackageUploads=lambda **kwargs: []),
            )
        },
        people={},
        me=me,
    )
    task_filter = TaskFilterOptions(
        team=None,
        start=D0,
        end=D2,
        recent_since=D1,
        old_since=D0,
        sources=frozenset(),
        show_expiration=False,
    )
    result = fetch_bugs(cast(Launchpad, lp), TeamConfig(), task_filter, FetchMode.todo, None)
    assert [t.number for t in result.tasks] == ["20"]
    assert all(kw["status"] == ACTIONABLE_BUG_STATUSES for kw in seen_kwargs)
    assert any(kw.get("structural_subscriber") is me for kw in seen_kwargs)
    assert any(kw.get("bug_subscriber") is me for kw in seen_kwargs)

    # todo --subscribed also works with lp.me when lp_team is unset
    seen_kwargs.clear()
    fetch_bugs(cast(Launchpad, lp), TeamConfig(), task_filter, FetchMode.subscribed, None)
    assert seen_kwargs[0]["bug_subscriber"] is me
    assert seen_kwargs[0]["tags"] == ["-bot-stop-nagging"]


@pytest.mark.asyncio
async def test_launchpad_find_cli_packages_and_extra_packages(monkeypatch):
    from startriage.config import StarTriageConfig
    from startriage.sources.launchpad import triage as lp_triage
    from startriage.sources.launchpad.models import LaunchpadTasks

    captured: list[TeamConfig] = []

    def fake_fetch(lp, team_cfg, filt, mode, update_filter, l1, l2):
        captured.append(team_cfg)
        return LaunchpadTasks([], lp, [], [], [])

    monkeypatch.setattr(lp_triage, "connect_launchpad", lambda _cred: object())
    monkeypatch.setattr(lp_triage, "fetch_bugs", fake_fetch)

    cfg = StarTriageConfig(
        team={
            "srv": TeamConfig(
                lp_team="ubuntu-server",
                lp_todo_tag="server-todo",
                lp_ignore_packages=["cloud-init", "curtin"],
                lp_packages=["openssh"],
            )
        }
    )

    # -p/--package: packages-only, drops subscriptions and ignore list, works without a team
    opts_only = TaskFilterOptions(
        team=None,
        start=D0,
        end=D2,
        recent_since=D1,
        old_since=D0,
        sources=frozenset(),
        packages=("cloud-init", "systemd"),
    )
    await lp_find(cfg, opts_only, FetchMode.triage)
    assert captured[-1].lp_team is None
    assert captured[-1].lp_subscriptions == []
    assert captured[-1].lp_packages == ["cloud-init", "systemd"]
    assert captured[-1].lp_ignore_packages == []

    # --extra-package: merges into team config and un-ignores explicitly requested package
    opts_extra = TaskFilterOptions(
        team="srv",
        start=D0,
        end=D2,
        recent_since=D1,
        old_since=D0,
        sources=frozenset(),
        extra_packages=("cloud-init", "openssh"),
    )
    await lp_find(cfg, opts_extra, FetchMode.triage)
    assert captured[-1].lp_subscriptions == [LPSubscription.packages, LPSubscription.bugs]
    assert captured[-1].lp_packages == ["openssh", "cloud-init"]
    assert captured[-1].lp_ignore_packages == ["curtin"]

    # --no-ignore-list: clears ignore list without mutating config.team
    opts_no_ignore = TaskFilterOptions(
        team="srv",
        start=D0,
        end=D2,
        recent_since=D1,
        old_since=D0,
        sources=frozenset(),
        ignore_disabled=True,
    )
    await lp_find(cfg, opts_no_ignore, FetchMode.triage)
    assert captured[-1].lp_ignore_packages == []
    assert cfg.get_team("srv").lp_ignore_packages == ["cloud-init", "curtin"]

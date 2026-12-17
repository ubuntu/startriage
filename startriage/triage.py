"""Library entry point: select and fetch triage data from all sources, without rendering."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from .config import ConfigError, StarTriageConfig, UpdateFilter, resolve_team_name
from .dates import parse_interval, triage_task_date_range
from .output import FailedTriageResult, TriageResult
from .source import FetchMode, TaskFilterOptions, TriageSource
from .sources.discourse.triage import find as discourse_find
from .sources.github.auth import get_github_token
from .sources.github.triage import find as github_find
from .sources.launchpad.finder import has_launchpad_credentials
from .sources.launchpad.triage import find as launchpad_find
from .sources.proposed.triage import find as proposed_find

SOURCES = {
    "launchpad": TriageSource(
        name="launchpad",
        find=launchpad_find,
        login_command="startriage login launchpad",
        is_logged_in=lambda cfg: has_launchpad_credentials(cfg.general.lp_credentials_file),
    ),
    "discourse": TriageSource(name="discourse", find=discourse_find),
    "github": TriageSource(
        name="github",
        find=github_find,
        login_command="startriage login github",
        is_logged_in=lambda cfg: get_github_token(cfg.general.github_token) is not None,
    ),
    "proposed": TriageSource(name="proposed", find=proposed_find),
}


def login_capable_sources(
    config: StarTriageConfig,
    source_filter: set[str] | None = None,
) -> tuple[frozenset[TriageSource], list[TriageSource]]:
    """Split login-capable sources usable without a team config into ``(logged_in, not_logged_in)``."""
    candidates = [
        s
        for s in SOURCES.values()
        if s.supports_no_team and (source_filter is None or s.name in source_filter)
    ]
    logged_in = frozenset(s for s in candidates if s.is_logged_in and s.is_logged_in(config))
    missing = [s for s in candidates if s not in logged_in]
    return logged_in, missing


def unauthenticated_sources(
    config: StarTriageConfig,
    opts: TaskFilterOptions,
    source_filter: set[str] | None = None,
) -> list[TriageSource]:
    """Login-capable sources skipped when running without a team because no credentials are stored."""
    if opts.team is not None or opts.packages:
        return []
    _, missing = login_capable_sources(config, source_filter)
    return [s for s in missing if s not in opts.sources]


def format_login_hint(missing: list[TriageSource], *, none_logged_in: bool = False) -> str:
    """Human-readable hint listing login commands for unauthenticated sources."""
    names = " / ".join(s.name for s in missing)
    cmds = "\n".join(f"  {s.login_command}" for s in missing if s.login_command)
    if none_logged_in:
        return (
            f"No team configured and not logged into {names}.\n"
            f"Log in to query your own subscriptions/items:\n{cmds}\n"
            "Or run 'startriage init' to configure a default team, or pass -t <team> / -p <pkg>."
        )
    return f"Hint: log in to {names} to include them when running without a team:\n{cmds}"


def resolve_sources(
    sources_arg: str | None, source_filter: set[str] | None = None
) -> frozenset[TriageSource]:
    """Resolve a comma-separated --source string to canonical source names."""
    if not sources_arg:
        result = set(SOURCES.values())
    else:
        result = set()
        unknown: list[str] = []
        for raw in sources_arg.split(","):
            key = raw.strip().lower()
            if not key:
                continue
            if key in SOURCES:
                result.add(SOURCES[key])
            else:
                unknown.append(key)
        if unknown:
            valid = ", ".join(SOURCES)
            raise ConfigError(f"Unknown source(s): {', '.join(unknown)}. Available: {valid}")
    if source_filter is not None:
        result = {s for s in result if s.name in source_filter}
    return frozenset(result)


def _parse_package_list(values: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    if not values:
        return ()
    result: list[str] = []
    for raw in values:
        for part in raw.split(","):
            pkg = part.strip()
            if pkg:
                result.append(pkg)
    return tuple(dict.fromkeys(result))


def build_filter(
    config: StarTriageConfig,
    *,
    team: str | None = None,
    interval: str | None = None,
    triage_day: str | None = None,
    sources: str | None = None,
    source_filter: set[str] | None = None,
    flag_recent: int = 7,
    flag_old: int = 30,
    show_expiration: bool = True,
    update_filter: UpdateFilter | None = None,
    packages: list[str] | tuple[str, ...] | None = None,
    extra_packages: list[str] | tuple[str, ...] | None = None,
    ignore_disabled: bool = False,
) -> TaskFilterOptions:
    """Build filter options from CLI-style values; see ``startriage triage --help`` for their meaning."""
    if interval and triage_day:
        raise ValueError("interval and triage_day are mutually exclusive")

    pkgs = _parse_package_list(packages)
    extra_pkgs = _parse_package_list(extra_packages)
    if pkgs and extra_pkgs:
        raise ValueError("packages and extra_packages are mutually exclusive")

    if interval:
        start, end = parse_interval(interval)
    else:
        start, end = triage_task_date_range(triage_day)

    now = datetime.now(timezone.utc)

    resolved_team = resolve_team_name(team, config)
    if sources:
        effective_sources = resolve_sources(sources, source_filter)
    elif pkgs:
        # -p/--package queries Launchpad source packages specifically.
        effective_sources = resolve_sources("launchpad", source_filter)
    elif resolved_team is None:
        # Without a team config, include every login-capable source with stored credentials.
        effective_sources, _ = login_capable_sources(config, source_filter)
        if extra_pkgs and (source_filter is None or "launchpad" in source_filter):
            effective_sources = effective_sources | {SOURCES["launchpad"]}
    else:
        effective_sources = resolve_sources(None, source_filter)

    return TaskFilterOptions(
        team=resolved_team,
        start=start,
        end=end,
        recent_since=now - timedelta(days=flag_recent),
        old_since=now - timedelta(days=flag_old),
        sources=effective_sources,
        show_expiration=show_expiration,
        update_filter=update_filter,
        packages=pkgs,
        extra_packages=extra_pkgs,
        ignore_disabled=ignore_disabled,
    )


async def fetch(
    config: StarTriageConfig,
    opts: TaskFilterOptions,
    mode: FetchMode = FetchMode.triage,
    on_result: Callable[[str, TriageResult], Awaitable[None]] | None = None,
) -> dict[str, TriageResult]:
    """Fetch all sources in *opts* concurrently, without rendering anything.

    Sources whose fetch raised come back as ``FailedTriageResult`` with ``.error`` set.
    *on_result* is awaited with each result as soon as its source is done.
    Nothing prompts the user: Launchpad fails without stored credentials (``startriage login launchpad``).

    Launchpad ``Task`` properties may query Launchpad synchronously on access;
    ``await result.to_dict()`` does that off the event loop.
    """
    sources = list(opts.sources)

    async def fetch_one(source: TriageSource) -> TriageResult:
        try:
            result = await source.find(config, opts, mode)
        except Exception as exc:
            result = FailedTriageResult(exc)
        if on_result is not None:
            await on_result(source.name, result)
        return result

    results = await asyncio.gather(*map(fetch_one, sources))
    return {s.name: r for s, r in zip(sources, results, strict=True)}

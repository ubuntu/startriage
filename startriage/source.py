from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Callable, Coroutine

from .config import StarTriageConfig, UpdateFilter
from .output import TriageResult


class FetchMode(StrEnum):
    """Which tasks a source fetches."""

    triage = "triage"  # date-range bugs for daily triage
    todo = "todo"  # tag-filtered housekeeping bugs
    subscribed = "subscribed"  # list subscribed bugs


@dataclass(frozen=True)
class TaskFilterOptions:
    team: str | None
    start: datetime
    end: datetime
    recent_since: datetime
    old_since: datetime
    sources: frozenset[TriageSource]
    show_expiration: bool = True
    update_filter: UpdateFilter | None = None
    # Explicit Launchpad source packages: when set, query ONLY these packages (no team subscriptions).
    packages: tuple[str, ...] = ()
    # Additional Launchpad source packages merged into the search.
    extra_packages: tuple[str, ...] = ()
    # Disable team.lp_ignore_packages (--no-ignore-list).
    ignore_disabled: bool = False


@dataclass(frozen=True)
class TriageSource:
    name: str
    find: Callable[[StarTriageConfig, TaskFilterOptions, FetchMode], Coroutine[Any, Any, TriageResult]]
    # Login-capable sources usable without a team config define both fields.
    login_command: str | None = None
    is_logged_in: Callable[[StarTriageConfig], bool] | None = None

    @property
    def supports_no_team(self) -> bool:
        return self.login_command is not None and self.is_logged_in is not None

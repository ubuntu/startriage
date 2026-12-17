"""Who had the last word on an item: the team ("ours") or someone else ("theirs").

Shared by all sources, which only differ in how they identify people (logins, usernames,
Launchpad person links) and in what counts as the item's last activity.
"""

from __future__ import annotations

from .config import UpdateFilter


def last_word_ours(last_actor: str | None, author: str | None, team: set[str] | None) -> bool | None:
    """Whether the team acted last on an item: a member other than the item's author.

    The author drives the item, so their activity never counts as ours, even if a member:
    a member's new item, or their answer to another member, still needs the rest of the team.
    None if unknown: no team members, or no last actor (e.g. a deleted user).
    """
    if team is None or last_actor is None:
        return None
    return last_actor != author and last_actor in team


def passes_update_filter(ours: bool | None, update_filter: UpdateFilter | str | None) -> bool:
    """Whether an item with last-word classification *ours* is shown for *update_filter*.

    Items of unknown classification are always shown.
    """
    if ours is None or update_filter in (None, UpdateFilter.all):
        return True
    return ours == (update_filter == UpdateFilter.ours)

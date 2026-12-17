"""Tests for the shared ours/theirs classification."""

from __future__ import annotations

import pytest

from startriage.actors import last_word_ours, passes_update_filter
from startriage.config import UpdateFilter

TEAM = {"A", "B"}


@pytest.mark.parametrize(
    "last, author, team, expected",
    [
        ("A", "A", TEAM, False),  # A (member) opened it, nobody else acted yet
        ("B", "A", TEAM, True),  # B (member) replied to A
        ("A", "A", TEAM, False),  # A answered B
        ("x", "A", TEAM, False),
        ("B", "x", TEAM, True),
        ("x", "x", TEAM, False),
        ("B", None, TEAM, True),  # deleted author
        (None, "A", TEAM, None),  # deleted last actor: unknown
        ("B", "A", None, None),  # team unknown
    ],
)
def test_last_word_ours(last, author, team, expected):
    assert last_word_ours(last, author, team) is expected


@pytest.mark.parametrize(
    "update_filter, shown",
    [
        (UpdateFilter.theirs, {False, None}),
        (UpdateFilter.ours, {True, None}),
        (UpdateFilter.all, {True, False, None}),
        (None, {True, False, None}),
        ("theirs", {False, None}),
    ],
)
def test_passes_update_filter(update_filter, shown):
    assert {ours for ours in (True, False, None) if passes_update_filter(ours, update_filter)} == shown

"""The client ``fixroom.init()`` made, where the integrations look it up per
request (so they work whether they were set up before or after init)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from ._client import FixroomClient

current: "Optional[FixroomClient]" = None


def get_client() -> "Optional[FixroomClient]":
    """The client ``fixroom.init()`` made, if any."""
    return current

from __future__ import annotations

from typing import Protocol


class MediaBackend(Protocol):
    """Common interface implemented by OS-specific media listeners (MPRIS, GSMTC, etc.)."""

    async def start(self) -> None:
        """Connect to the OS media system and begin emitting PlayerSnapshots."""
        ...

    async def stop(self) -> None:
        """Cleanly unsubscribe and release OS resources."""
        ...

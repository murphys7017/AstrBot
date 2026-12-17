from astrbot import __version__ as _ASTRBOT_VERSION
from astrbot.core.utils.session_waiter import (
    SessionController,
    SessionWaiter,
    session_waiter,
)


def get_astrbot_version() -> str:
    """Return the running AstrBot Core version."""
    return _ASTRBOT_VERSION


__all__ = [
    "SessionController",
    "SessionWaiter",
    "get_astrbot_version",
    "session_waiter",
]

from typing import TYPE_CHECKING, Any

from .changes import AlertChange, AlertTracker
from .meteoalert import (
    Meteoalert,
    ServerError,
    UnexpectedError,
    WrongCountry,
    awareness_level,
    update_geocodes,
)

if TYPE_CHECKING:
    from .aio import AsyncMeteoalert, async_update_geocodes

__all__ = [
    "AlertChange",
    "AlertTracker",
    "AsyncMeteoalert",
    "Meteoalert",
    "ServerError",
    "UnexpectedError",
    "WrongCountry",
    "async_update_geocodes",
    "awareness_level",
    "update_geocodes",
]

_ASYNC = ("AsyncMeteoalert", "async_update_geocodes")


def __getattr__(name: str) -> Any:
    # The async client needs aiohttp, an optional extra, so it's imported
    # only when asked for
    if name in _ASYNC:
        try:
            from . import aio
        except ModuleNotFoundError as err:
            if err.name != "aiohttp":
                raise
            raise ImportError(
                f"{name} needs aiohttp: pip install \"meteoalarmapi[async]\"") from err
        return getattr(aio, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

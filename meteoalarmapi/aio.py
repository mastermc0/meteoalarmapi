"""The asyncio client, on aiohttp (pip install "meteoalarmapi[async]").

AsyncMeteoalert and async_update_geocodes() work like Meteoalert and
update_geocodes(), with the same alerts, ranking and exceptions, but fetch
with an aiohttp.ClientSession that the caller owns and passes in.
"""

import asyncio
import json

import aiohttp

from . import meteoalert as _core
from .meteoalert import (
    ALIASES_FALLBACK,
    ALIASES_NAME,
    GEOCODES_FALLBACK,
    GEOCODES_FILE,
    GEOCODES_LISTING,
    ServerError,
    UnexpectedError,
    _aliases_failed,
    _check_status,
    _decode,
    _fresh_aliases,
    _is_fresh,
    _is_same_point,
    _MeteoalertBase,
    _newest_geocodes_name,
    _parse_feed,
    _rechecked,
    _store_aliases,
    parse_aliases,
    resolve_geocodes,
)


def _timeout(read_timeout=None):
    # Like requests' timeout: a limit on connecting and on each read, not on
    # the whole download, which for the geocodes file is 33 MB
    return aiohttp.ClientTimeout(sock_connect=_core.TIMEOUT,
                                 sock_read=read_timeout or _core.TIMEOUT)


async def _request(session, url, read_timeout=None):
    """(status code, body), with the body read only for a 200. Retried once
    after RETRY_DELAY when the server returns a 5xx, like Meteoalert."""
    for retry in (False, True):
        status, body = await _request_once(session, url, read_timeout)
        if status < 500 or retry:
            return status, body
        await asyncio.sleep(_core.RETRY_DELAY)


async def _request_once(session, url, read_timeout=None):
    try:
        async with session.get(url, timeout=_timeout(read_timeout)) as response:
            body = await response.read() if response.status == 200 else None
            return response.status, body
    except Exception as err:
        # asyncio.TimeoutError has no message of its own
        raise UnexpectedError(str(err) or f"{type(err).__name__} fetching {url}") from err


async def _get(session, url):
    """The body for url, raising ServerError/UnexpectedError unless it's a 200"""
    status, body = await _request(session, url)
    _check_status(status)
    return body


async def _listing(session):
    try:
        return json.loads(await _get(session, GEOCODES_LISTING))
    except ValueError as err:
        raise UnexpectedError(f"Unexpected geocodes listing: {err}") from err


async def _latest_geocodes_name(session):
    return _newest_geocodes_name(await _listing(session))


async def async_get_aliases(session):
    """get_aliases() for asyncio, fetching with session (an aiohttp.ClientSession).
    Both share the one in-memory copy."""
    fresh = _fresh_aliases()
    if fresh is not None:
        return fresh
    try:
        ref = "master"
        try:
            version = _newest_geocodes_name(await _listing(session), ALIASES_NAME, "aliases")
        except (ServerError, UnexpectedError):
            if _core._aliases:
                raise
            ref, version = ALIASES_FALLBACK
        if _core._aliases.get("version") == version:
            return _store_aliases(version, _core._aliases["map"])
        url = GEOCODES_FILE.format(ref=ref, name=version)
        return _store_aliases(version, parse_aliases(_decode(await _get(session, url), url)))
    except (ServerError, UnexpectedError) as err:
        return _aliases_failed(err)


def _decode_and_resolve(point, body, version):
    return resolve_geocodes(*point, _decode(body, version), version)


async def async_update_geocodes(session, latitude, longitude, geocodes=None, outdated=False):
    """update_geocodes() for asyncio, fetching with session (an aiohttp.ClientSession).

    Reading the 33 MB geocodes file runs in the event loop's default executor,
    so it doesn't block the loop.
    """
    point = (float(latitude), float(longitude))
    same_point = _is_same_point(point, geocodes)
    if same_point and _is_fresh(geocodes, outdated):
        return geocodes

    ref = "master"
    try:
        version = await _latest_geocodes_name(session)
    except (ServerError, UnexpectedError):
        if same_point:
            raise
        # A first setup shouldn't depend on the listing
        ref, version = GEOCODES_FALLBACK

    if same_point and geocodes.get("version") == version:
        return _rechecked(geocodes)
    body = await _get(session, GEOCODES_FILE.format(ref=ref, name=version))
    return await asyncio.get_running_loop().run_in_executor(
        None, _decode_and_resolve, point, body, version)


class AsyncMeteoalert(_MeteoalertBase):
    """Alerts from MeteoAlarm for asyncio, fetched with an aiohttp.ClientSession.

    Takes the same arguments as Meteoalert, plus session, which the caller
    owns (this never closes it). In Home Assistant, pass
    async_get_clientsession(hass).
    """

    def __init__(self, country, province=None, language="en-GB",
                 latitude=None, longitude=None, geocodes=None, *, session, partial=False,
                 include_green=False, expired_max_age=_core.EXPIRED_MAX_AGE):
        super().__init__(country, province, language, latitude, longitude, geocodes,
                         partial=partial, include_green=include_green,
                         expired_max_age=expired_max_age)
        self.session = session

    async def async_get_alert(self):
        """The most severe alert for the location, or {} when there is none"""
        alerts = await self.async_get_alerts()
        return alerts[0] if alerts else {}

    async def async_get_alerts(self, include_expired=True):
        """Every alert for the location, most severe first. See Meteoalert.get_alerts()."""
        alerts = await self._async_alerts()
        aliases = await async_get_aliases(self.session) if self._needs_aliases(alerts) else {}
        return self._ranked(self._matching(alerts, aliases), include_expired)

    async def async_suggest_areas(self, name=None):
        """Area names in the feed that contain name. See Meteoalert.suggest_areas()."""
        return self._suggested_areas(await self._async_alerts(), name)

    async def _async_alerts(self):
        """The feed's alerts. Some feeds are over 10 MB, so they're decoded and
        read in the event loop's default executor, so as not to block the loop."""
        url = self._feed_url()
        status, body = await _request(self.session, url, _core.FEED_TIMEOUT)
        self.check_status_code(status)
        return await asyncio.get_running_loop().run_in_executor(
            None, self._read_feed, body, url)

    def _read_feed(self, body, url):
        return self._alerts(_parse_feed(_decode(body, url)))

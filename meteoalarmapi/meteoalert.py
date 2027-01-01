"""Weather alerts for a European region from MeteoAlarm.org.

Reads the country's warnings from MeteoAlarm's JSON API, each a whole CAP
alert, and keeps those whose areas match the region (by name, code or point).

The matching, parsing and ranking do no I/O and are shared by the requests
client here (Meteoalert) and the aiohttp one in aio.py (AsyncMeteoalert).
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

# An alert, a geocodes dict or a piece of a feed: JSON objects, so any keys
JSONObject = dict[str, Any]
# (lat, lon)
Point = tuple[float, float]
# {(type, code): EMMA_ID}
Aliases = dict[tuple[str, str], str]


class WrongCountry(Exception):
    pass


class ServerError(Exception):
    pass


class UnexpectedError(Exception):
    pass


# CAP severities, least to most severe
SEVERITIES = ["Unknown", "Minor", "Moderate", "Severe", "Extreme"]
TIMEOUT = 10
# The wait for each read of a country's feed, the first byte included. Some
# feeds are large and slow to start: Germany's (13 MB) took 22-30 seconds to
# its first byte on 11 Dec 2026. Connecting still has TIMEOUT.
FEED_TIMEOUT = 60
# Seconds to wait before the one retry after a 5xx: MeteoAlarm's servers
# return brief, random 500s that usually pass within seconds
RETRY_DELAY = 2
# A legacy Atom feed entry's link to its area:
# https://meteoalarm.org?geocode=EMMA_ID:FR035
LINK_EMMA_ID = re.compile(r"[?&]geocode=EMMA_ID:(\w+)")
# The JSON feed keeps about five days of expired warnings. The legacy Atom
# feed kept those that expired since the start of yesterday (UTC), so for 24
# to 48 hours. By default keep them for 48 hours (the expired_max_age option).
EXPIRED_MAX_AGE = timedelta(hours=48)
# A province that looks like an EMMA_ID code (FR035, CZ03101), which may need
# the aliases file to match a feed that gives areas as NUTS or other codes
EMMA_ID_CODE = re.compile(r"[A-Za-z]{2}\d{3,}")


def _utcnow() -> datetime:
    # A function so tests can patch the clock
    return datetime.now(timezone.utc)


def parse_polygon(text: str | None) -> list[Point]:
    """CAP polygon text ("lat,lon lat,lon ...") as a list of (lat, lon)"""
    points = []
    for pair in (text or "").split():
        try:
            lat, lon = pair.split(",")
            points.append((float(lat), float(lon)))
        except ValueError:
            continue
    return points


def point_in_polygon(point: Point, polygon: list[Point]) -> bool:
    """Ray casting on lat/lon, treated as flat: fine for warning-sized areas"""
    if len(polygon) < 3:
        return False
    lat, lon = point
    inside = False
    for (lat1, lon1), (lat2, lon2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (lat1 > lat) != (lat2 > lat):
            crossing = lon1 + (lat - lat1) * (lon2 - lon1) / (lat2 - lat1)
            if lon < crossing:
                inside = not inside
    return inside


def point_in_geometry(point: Point, geometry: JSONObject) -> bool:
    """Whether (lat, lon) is inside a GeoJSON Polygon or MultiPolygon"""
    coordinates = geometry.get("coordinates") or []
    if geometry.get("type") == "Polygon":
        polygons = [coordinates]
    elif geometry.get("type") == "MultiPolygon":
        polygons = coordinates
    else:
        return False
    for rings in polygons:
        # The first ring is the outline and any others are holes, so the
        # point is inside when an odd number of rings contain it
        inside = False
        for ring in rings:
            # GeoJSON positions are [lon, lat]
            if point_in_polygon(point, [(lat, lon) for lon, lat, *_ in ring]):
                inside = not inside
        if inside:
            return True
    return False


# MeteoAlarm publishes the outlines of the EMMA_ID areas on its Redistribution
# Hub, from this GitLab repository. Each version is a new file named by date.
GEOCODES_LISTING = ("https://gitlab.com/api/v4/projects/meteoalarm-pm-group%2Fdocuments"
                    "/repository/tree?per_page=100")
GEOCODES_FILE = "https://gitlab.com/meteoalarm-pm-group/documents/-/raw/{ref}/{name}"
GEOCODES_NAME = re.compile(r"MeteoAlarm_Geocodes_\d{4}_\d{2}_\d{2}\.json")
# A known version pinned to its commit, which stays available even if the
# file is later removed, for when the listing can't be read
GEOCODES_FALLBACK = ("9bdb5f4dbe996ea627037682b6c3f5e96c44225e",
                     "MeteoAlarm_Geocodes_2026_07_31.json")
# How often update_geocodes() looks for a new version: routinely, and when
# get_alerts() has seen an EMMA_ID it doesn't know
GEOCODES_MAX_AGE = timedelta(days=30)
GEOCODES_OUTDATED_MAX_AGE = timedelta(days=1)
# Beside it, the aliases file maps the other codes feeds give areas as (NUTS2,
# NUTS3, FIPS, CISORP, WARNCELLID) to EMMA_IDs. It's small (40 KB), so it's
# downloaded when first needed and kept in memory, checked again daily.
ALIASES_NAME = re.compile(r"MeteoAlarm_Geocodes-Aliases_\d{4}_\d{2}_\d{2}\.csv")
ALIASES_FALLBACK = ("b6acb3f8de9d2a34692c9409b54c4fae016bdaec",
                    "MeteoAlarm_Geocodes-Aliases_2026_11_13.csv")
ALIASES_MAX_AGE = timedelta(days=1)
# The two EU country codes that aren't ISO 3166 ones. The geocodes file has
# used ISO codes so far, but EU sources often use these.
ISO_COUNTRIES = {"UK": "GB", "EL": "GR"}
# {"map": {(type, code): EMMA_ID}, "version": file name, "checked": datetime},
# shared by Meteoalert and AsyncMeteoalert
_aliases: dict[str, Any] = {}


def _check_status(status_code: int) -> None:
    """Raise ServerError/UnexpectedError unless status_code is 200"""
    if status_code >= 500:
        raise ServerError(f"Server error - status code: {status_code}")
    if status_code != 200:
        raise UnexpectedError(f"Server returned unexpected status code: {status_code}")


def _decode(content: bytes, url: str) -> str:
    """A response body as text, raising UnexpectedError when it isn't UTF-8"""
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as err:
        raise UnexpectedError(f"Unexpected response from {url}, not UTF-8: {err}") from err


def _as_list(value: Any) -> list[Any]:
    """A JSON value as a list: [] for None, [value] for a single item"""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _parse_feed(text: str) -> list[Any]:
    """The warnings list of a JSON feed ({"warnings": [{"alert": ...}, ...]}).

    Raises UnexpectedError for anything else, such as a maintenance page or a
    cut-off download, so callers only see the library's exceptions."""
    try:
        feed = json.loads(text)
    except ValueError as err:
        raise UnexpectedError(f"Unexpected response from MeteoAlarm, not JSON: {err}") from err
    warnings = feed.get("warnings") if isinstance(feed, dict) else None
    if not isinstance(warnings, list):
        raise UnexpectedError("Unexpected response from MeteoAlarm: no list of warnings")
    return warnings


def _moment(value: Any) -> datetime | None:
    """A CAP time (2024-01-01T12:00:00+01:00) as a datetime, or None"""
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def awareness_level(alert: JSONObject) -> int | None:
    """The number of an alert's awareness level ("3; orange; Severe"): 1 green
    (no warning), 2 yellow, 3 orange or 4 red. None if the alert has no level:
    it isn't taken from the severity, as the two often differ."""
    match = re.match(r"\s*(\d+)", str(alert.get("awareness_level") or ""))
    return int(match.group(1)) if match else None


def _request(url: str, read_timeout: float | None = None) -> requests.Response:
    """requests.get(url), retried once after RETRY_DELAY when the server
    returns a 5xx. Other errors raise UnexpectedError. read_timeout replaces
    TIMEOUT for each read."""
    response = _request_once(url, read_timeout)
    if response.status_code >= 500:
        time.sleep(RETRY_DELAY)
        response = _request_once(url, read_timeout)
    return response


def _request_once(url: str, read_timeout: float | None) -> requests.Response:
    try:
        return requests.get(url, timeout=(TIMEOUT, read_timeout or TIMEOUT))
    except Exception as err:
        raise UnexpectedError(str(err)) from err


def _get(url: str) -> requests.Response:
    """The response for url, raising ServerError/UnexpectedError unless it's a 200"""
    response = _request(url)
    _check_status(response.status_code)
    return response


def _newest_geocodes_name(listing: Any, pattern: re.Pattern[str] = GEOCODES_NAME,
                          what: str = "geocodes") -> str:
    """The newest geocodes (or aliases) file name in MeteoAlarm's decoded listing"""
    try:
        names: list[str] = [item["path"] for item in listing
                            if pattern.fullmatch(item.get("path") or "")]
    except (TypeError, AttributeError, KeyError) as err:
        raise UnexpectedError(f"Unexpected geocodes listing: {err}") from err
    if not names:
        raise UnexpectedError(f"MeteoAlarm's listing has no {what} file")
    # The dates are zero-padded, so the newest name sorts last
    return max(names)


def _listing() -> Any:
    try:
        return _get(GEOCODES_LISTING).json()
    except ValueError as err:
        raise UnexpectedError(f"Unexpected geocodes listing: {err}") from err


def latest_geocodes_name() -> str:
    """The name of MeteoAlarm's newest geocodes file"""
    return _newest_geocodes_name(_listing())


def parse_aliases(text: str) -> Aliases:
    """{(type, code): EMMA_ID} from the aliases file (CODE,ALIAS_CODE,ALIAS_TYPE)"""
    rows = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not {"CODE", "ALIAS_CODE", "ALIAS_TYPE"} <= set(rows.fieldnames or []):
        raise UnexpectedError(f"Unexpected aliases file, with columns {rows.fieldnames}")
    return {(row["ALIAS_TYPE"].strip(), row["ALIAS_CODE"].strip()): row["CODE"].strip()
            for row in rows if row["CODE"] and row["ALIAS_CODE"] and row["ALIAS_TYPE"]}


# The steps of get_aliases() that fetch nothing, shared with the async client

def _fresh_aliases() -> Aliases | None:
    """The cached aliases when checked within ALIASES_MAX_AGE, else None"""
    if _aliases and _utcnow() - _aliases["checked"] < ALIASES_MAX_AGE:
        mapping: Aliases = _aliases["map"]
        return mapping
    return None


def _store_aliases(version: str, mapping: Aliases) -> Aliases:
    _aliases.update(map=mapping, version=version, checked=_utcnow())
    return mapping


def _aliases_failed(err: Exception) -> Aliases:
    """After a failed download: the cached aliases, however old, or raise"""
    if _aliases:
        mapping: Aliases = _aliases["map"]
        return mapping
    raise err


def get_aliases() -> Aliases:
    """The aliases file as {(type, code): EMMA_ID}, downloaded when first
    needed and again when a newer file appears (checked daily).

    When MeteoAlarm can't be reached, the last download is kept; without one,
    this raises ServerError/UnexpectedError.
    """
    fresh = _fresh_aliases()
    if fresh is not None:
        return fresh
    try:
        ref = "master"
        try:
            version = _newest_geocodes_name(_listing(), ALIASES_NAME, "aliases")
        except (ServerError, UnexpectedError):
            if _aliases:
                raise
            ref, version = ALIASES_FALLBACK
        if _aliases.get("version") == version:
            return _store_aliases(version, _aliases["map"])
        url = GEOCODES_FILE.format(ref=ref, name=version)
        return _store_aliases(version, parse_aliases(_decode(_get(url).content, url)))
    except (ServerError, UnexpectedError) as err:
        return _aliases_failed(err)


def iter_geocodes(text: str) -> Iterator[JSONObject]:
    """The features of a geocodes file (a GeoJSON FeatureCollection), one at a
    time, so the 33 MB file is never decoded into memory all at once"""
    match = re.search(r'"features"\s*:\s*\[', text)
    if not match:
        raise UnexpectedError("The geocodes file has no features")
    decoder = json.JSONDecoder()
    index = match.end()
    while True:
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text) or text[index] == "]":
            return
        try:
            feature, index = decoder.raw_decode(text, index)
        except ValueError as err:
            raise UnexpectedError(f"Unexpected geocodes file: {err}") from err
        yield feature


def resolve_geocodes(latitude: float, longitude: float, text: str, version: str) -> JSONObject:
    """The EMMA_ID areas containing a point, from a geocodes file's text.

    Returns the dict that Meteoalert(geocodes=...) and update_geocodes() take:
    the matching codes, every code of the same country (to notice new ones),
    the point, the file version and when it was checked. It's JSON-safe, so
    the caller can store it.

    countries and covered_countries tell whether the point is in the country
    whose feed is read: the codes of the countries whose areas contain it, and
    of every country with areas in the file, always as ISO 3166 codes (GB
    and GR, even if the file says UK or EL). The outlines are coarse, so near
    a border a point can be in no area or only in a neighbour's. So it's
    likely outside a country that is in covered_countries when countries isn't
    empty and doesn't have it; otherwise the file can't tell.
    """
    point = (float(latitude), float(longitude))
    areas = []
    for feature in iter_geocodes(text):
        properties = feature.get("properties") or {}
        if properties.get("type") == "EMMA_ID" and properties.get("code"):
            inside = point_in_geometry(point, feature.get("geometry") or {})
            country: Any = properties.get("country")
            areas.append((properties["code"], ISO_COUNTRIES.get(country, country), inside))
    countries = {country for _, country, inside in areas if inside}
    return {
        "codes": [code for code, _, inside in areas if inside],
        "known": sorted(code for code, country, _ in areas if country in countries),
        "countries": sorted(filter(None, countries)),
        "covered_countries": sorted({country for _, country, _ in areas if country}),
        "latitude": point[0],
        "longitude": point[1],
        "version": version,
        "checked": _utcnow().isoformat(),
    }


def update_geocodes(latitude: float, longitude: float, geocodes: JSONObject | None = None,
                    outdated: bool = False) -> JSONObject:
    """The EMMA_ID areas for a point, downloaded only when needed.

    Pass the dict from the last call (or None the first time) and store what
    comes back. Without one, or for a different point, this downloads the
    newest geocodes file (33 MB). Otherwise it checks MeteoAlarm's listing
    (a few KB) once GEOCODES_MAX_AGE has passed, or GEOCODES_OUTDATED_MAX_AGE
    when outdated (Meteoalert.geocodes_outdated), and downloads again only
    when there's a newer file.

    It can take a while and raises ServerError/UnexpectedError when MeteoAlarm
    can't be reached, so call it outside get_alerts() and keep the previous
    dict on an error. With asyncio, use async_update_geocodes() instead.
    """
    point = (float(latitude), float(longitude))
    same_point = _is_same_point(point, geocodes)
    if geocodes and same_point and _is_fresh(geocodes, outdated):
        return geocodes

    ref = "master"
    try:
        version = latest_geocodes_name()
    except (ServerError, UnexpectedError):
        if same_point:
            raise
        # A first setup shouldn't depend on the listing
        ref, version = GEOCODES_FALLBACK

    if geocodes and same_point and geocodes.get("version") == version:
        return _rechecked(geocodes)
    url = GEOCODES_FILE.format(ref=ref, name=version)
    text = _decode(_get(url).content, url)
    return resolve_geocodes(*point, text, version)


# The steps of update_geocodes() that fetch nothing, shared with
# async_update_geocodes()

def _is_same_point(point: Point, geocodes: JSONObject | None) -> bool:
    return bool(geocodes and (geocodes.get("latitude"), geocodes.get("longitude")) == point)


def _is_fresh(geocodes: JSONObject, outdated: bool) -> bool:
    """Whether geocodes were checked recently enough to skip the listing"""
    max_age = GEOCODES_OUTDATED_MAX_AGE if outdated else GEOCODES_MAX_AGE
    try:
        checked = datetime.fromisoformat(geocodes["checked"])
    except (KeyError, TypeError, ValueError):
        return False
    return _utcnow() - checked < max_age


def _rechecked(geocodes: JSONObject) -> JSONObject:
    return {**geocodes, "checked": _utcnow().isoformat()}


class _MeteoalertBase:
    """What Meteoalert and AsyncMeteoalert share: the location, matching the
    feed's alerts to it, parsing them and ranking them. No I/O."""

    endpoint = "https://feeds.meteoalarm.org/api/v1/warnings/feeds-{0}"

    def __init__(self, country: str, province: str | None = None, language: str = "en-GB",
                 latitude: float | None = None, longitude: float | None = None,
                 geocodes: JSONObject | None = None, *, partial: bool = False,
                 include_green: bool = False,
                 expired_max_age: timedelta | None = EXPIRED_MAX_AGE) -> None:
        """Alerts for a province (name or EMMA_ID code), a point, or both.

        latitude/longitude match alerts whose area polygon contains the point,
        for countries such as Norway whose feeds have no named provinces. With
        both, an alert matching either is included.

        Most feeds give areas only as codes, without polygons. To match those
        by point too, pass geocodes from update_geocodes(). After
        get_alerts(), geocodes_outdated is True when the feed had an EMMA_ID
        that geocodes doesn't know, a sign to call update_geocodes() again.
        Feeds that give areas as NUTS, FIPS or other codes are matched to
        EMMA_IDs through MeteoAlarm's aliases file (see get_aliases()), which
        is downloaded only when geocodes or an EMMA_ID province needs it.

        A province name matches only a whole area name, in any of the
        alert's languages. With partial=True, it
        also matches the areas whose names contain it, as it did before 0.7.0,
        such as 'Coast and fjords in Rogaland' for 'Rogaland'. After
        get_alerts(), province_matched is True when a feed entry matched the
        province as a whole name or code, and partial_areas lists the areas
        in the feed whose names contain the province (whatever partial is).
        Together they tell when a name is likely only part of an area name.

        The JSON feed also lists green alerts (awareness level 1: no
        warning) and about five days of expired ones, which the legacy Atom
        feed didn't. By default green ones are left out, and expired ones
        once they expired more than expired_max_age (48 hours) ago; the Atom
        feed kept them for 24 to 48 hours. include_green=True keeps green ones, ranked below
        every other alert; expired_max_age=None keeps every expired one the
        feed has. These apply to suggest_areas() and partial_areas too.
        """
        if (latitude is None) != (longitude is None):
            raise ValueError("latitude and longitude must be given together")
        if province is None and latitude is None and not geocodes:
            raise ValueError("a province or a latitude and longitude is required")
        self.country = country.lower()
        self.province = province
        self.language = language
        self.point: Point | None = (
            None if latitude is None or longitude is None else (float(latitude), float(longitude)))
        self.geocodes = geocodes
        self.geocodes_outdated = False
        self.partial = partial
        self.include_green = include_green
        self.expired_max_age = expired_max_age
        self.province_matched = False
        self.partial_areas: list[str] = []
        self._aliases: Aliases = {}

    def _feed_url(self) -> str:
        return self.endpoint.format(self.country)

    def _alerts(self, warnings: list[Any]) -> list[JSONObject]:
        """The CAP alerts in a JSON feed's warnings, in feed order, leaving out
        repeats and, unless asked for, green ones (awareness level 1: no
        warning) and those that expired more than expired_max_age ago. The
        JSON feed keeps days of them, which the legacy Atom feed didn't."""
        alerts: list[JSONObject] = []
        seen = set()
        for warning in warnings:
            alert = warning.get("alert") if isinstance(warning, dict) else None
            if not isinstance(alert, dict):
                continue
            infos = [info for info in _as_list(alert.get("info")) if isinstance(info, dict)]
            identifier = alert.get("identifier")
            if (not infos or identifier is not None and identifier in seen
                    or not self.include_green and all(self._is_green(info) for info in infos)
                    or all(self._expired_long_ago(info.get("expires")) for info in infos)):
                continue
            seen.add(identifier)
            alerts.append(alert)
        return alerts

    @staticmethod
    def _is_green(info: JSONObject) -> bool:
        """Whether a CAP info's awareness_level is 1 (green: no warning)"""
        for parameter in _as_list(info.get("parameter")):
            if isinstance(parameter, dict) and parameter.get("valueName") == "awareness_level":
                return bool(re.match(r"\s*1\b", str(parameter.get("value"))))
        return False

    def _expired_long_ago(self, expires: Any) -> bool:
        moment = _moment(expires)
        if self.expired_max_age is None or moment is None:
            return False
        return moment <= _utcnow() - self.expired_max_age

    @staticmethod
    def _entries(alert: JSONObject) -> Iterator[JSONObject]:
        """An alert's areas, one per area and language, as dicts with the
        legacy Atom feed's keys (cap:areaDesc, cap:geocode, cap:polygon), so
        is_location_match() and the other matching methods take either"""
        for info in _as_list(alert.get("info")):
            if not isinstance(info, dict):
                continue
            for area in _as_list(info.get("area")):
                if isinstance(area, dict):
                    yield {"cap:areaDesc": area.get("areaDesc"),
                           "cap:geocode": area.get("geocode"),
                           "cap:polygon": area.get("polygon")}

    def _needs_aliases(self, alerts: list[JSONObject]) -> bool:
        """Whether matching needs the aliases file: when geocodes or a province
        that looks like an EMMA_ID is to be matched, and an area in the feed
        has codes but no EMMA_ID among them"""
        wants_codes = bool(self.geocodes) or (
            self.province is not None and bool(EMMA_ID_CODE.fullmatch(str(self.province).strip())))
        if not wants_codes:
            return False
        for alert in alerts:
            for entry in self._entries(alert):
                geocodes = [g for g in _as_list(entry["cap:geocode"]) if isinstance(g, dict)]
                if geocodes and not any(g.get("valueName") == "EMMA_ID" for g in geocodes):
                    return True
        return False

    def _matching(self, alerts: list[JSONObject],
                  aliases: Aliases | None = None) -> list[JSONObject]:
        """The alerts with an area matching the location, in feed order. Also
        sets geocodes_outdated, province_matched and partial_areas. aliases
        ({(type, code): EMMA_ID}) maps the feed's other codes to EMMA_IDs."""
        self._aliases = aliases or {}
        codes = set((self.geocodes or {}).get("codes") or [])
        known = set((self.geocodes or {}).get("known") or [])
        self.geocodes_outdated = False
        self.province_matched = False
        partial_areas: dict[str, str] = {}

        matching = []
        for alert in alerts:
            matched = False
            for entry in self._entries(alert):
                emma_ids = self._entry_emma_ids(entry) if self.geocodes else set()
                # An area without a polygon can only be matched by its code, so
                # a code missing from geocodes means they need updating
                if not entry.get("cap:polygon") and not emma_ids <= known:
                    self.geocodes_outdated = True
                province_match = (self.province is not None
                                  and self.is_location_match(entry, self.province))
                self.province_matched |= province_match
                containing = self._containing_areas(entry, self.province)
                for area in containing:
                    partial_areas.setdefault(area.casefold(), area)
                matched |= bool(
                    province_match
                    or self.partial and containing
                    or self.point is not None and self.is_point_match(entry, self.point)
                    or emma_ids & codes)
            if matched:
                matching.append(alert)
        self.partial_areas = sorted(partial_areas.values(), key=str.casefold)
        return matching

    def _ranked(self, alerts: list[JSONObject], include_expired: bool) -> list[JSONObject]:
        """The alerts parsed, most severe first"""
        parsed = [self._parse_alert(alert) for alert in alerts]
        if not include_expired:
            # Feeds keep warnings for a while after they end
            parsed = [a for a in parsed if not self.is_expired(a.get("expires"))]
        return sorted(parsed, key=self.alert_rank, reverse=True)

    def _parse_alert(self, alert: JSONObject) -> JSONObject:
        """The CAP info in the requested language (or the first one) as a dict,
        plus the message fields needed to track an alert across updates"""
        infos = [info for info in _as_list(alert.get("info")) if isinstance(info, dict)]
        if not infos:
            return {}
        info = next((i for i in infos if self.language in (i.get("language") or "")),
                    infos[0])

        data: JSONObject = {}
        for key, value in info.items():
            # The JSON feed gives fields CAP allows several of (category,
            # responseType) as lists; one value reads as before, as text
            if isinstance(value, list) and len(value) == 1:
                value = value[0]
            if isinstance(value, str):
                data[key] = value
        for parameter in _as_list(info.get("parameter")):
            if isinstance(parameter, dict):
                name: Any = parameter.get("valueName")
                data[name] = parameter.get("value")

        # Each CAP message has its own identifier; an Update or Cancel lists
        # the messages it replaces in references
        data["identifier"] = alert.get("identifier")
        data["message_type"] = alert.get("msgType")
        data["references"] = alert.get("references")
        data["sent"] = alert.get("sent")
        return data

    def alert_rank(self, data: JSONObject) -> tuple[bool, bool, int, int, bool, float, str]:
        """Sort key for an alert, the highest first: (not expired, not green,
        awareness level, severity, started, earliest onset, identifier). A
        green alert (level 1: no warning, kept with include_green=True) ranks
        below any other. Between equally severe alerts, one that has started
        comes before one that hasn't, then the earliest onset; the identifier
        only keeps the order from depending on the feed's."""
        level = awareness_level(data) or 0
        severity = data.get("severity")
        # CAP: without an onset, an alert starts when it takes effect, and
        # without that, when it's sent
        onset = next((moment for moment in map(_moment, (
            data.get("onset"), data.get("effective"), data.get("sent"))) if moment), None)
        return (
            not self.is_expired(data.get("expires")),
            level != 1,
            level,
            SEVERITIES.index(severity) if severity in SEVERITIES else 0,
            onset is None or onset <= _utcnow(),
            -onset.timestamp() if onset else float("-inf"),
            data.get("identifier") or "",
        )

    @staticmethod
    def is_expired(expires: Any) -> bool:
        """Whether a CAP time (2024-01-01T12:00:00+01:00) is in the past"""
        moment = _moment(expires)
        return moment is not None and moment <= _utcnow()

    def _suggested_areas(self, alerts: list[JSONObject], name: str | None) -> list[str]:
        """The area names in the alerts that contain name, ignoring case, sorted.

        Each is a whole area as is_location_match() splits areaDesc, so it
        matches when used as the province."""
        areas: dict[str, str] = {}
        for alert in alerts:
            for entry in self._entries(alert):
                for area in self._containing_areas(
                        entry, self.province if name is None else name, exclude_whole=False):
                    areas.setdefault(area.casefold(), area)
        return sorted(areas.values(), key=str.casefold)

    @staticmethod
    def _containing_areas(entry: JSONObject, name: str | None,
                          exclude_whole: bool = True) -> list[str]:
        """The whole areas in an entry's areaDesc whose names contain name,
        ignoring case, leaving out one that is name itself unless
        exclude_whole is False"""
        text = str("" if name is None else name).strip().casefold()
        if not text:
            return []
        areas = []
        for area in re.split(r"[,;|()]", entry.get("cap:areaDesc") or ""):
            area = area.strip()
            if text in area.casefold() and not (exclude_whole and area.casefold() == text):
                areas.append(area)
        return areas

    def is_location_match(self, entry: JSONObject, province: str) -> bool:
        # Attempt to match the province first by name, as a whole area in the
        # areaDesc list: "Savoie" doesn't match "Haute Savoie", nor "Ceuta"
        # "Costa - Ceuta". Feeds separate areas with "," ";" or "|", and some
        # add places in brackets: "Kraj Vysočina (Telč, Jihlava)".
        name = re.escape(str(province).strip())
        if name and re.search(rf"(?:^|[,;|()])\s*{name}\s*(?=[,;|()]|$)",
                              entry.get("cap:areaDesc") or "", re.IGNORECASE):
            return True

        # then by code, ignoring case: the entry's geocode (EMMA_ID, NUTS,
        # FIPS...) or the EMMA_ID it's an alias of
        code = str(province).strip().casefold()
        codes = {str(geocode.get("value")).casefold()
                 for geocode in _as_list(entry.get("cap:geocode")) if isinstance(geocode, dict)}
        codes |= {emma_id.casefold() for emma_id in self._entry_emma_ids(entry)}
        return bool(code) and code in codes

    @staticmethod
    def is_point_match(entry: JSONObject, point: Point) -> bool:
        """Whether (lat, lon) is inside any of the entry's cap:polygon areas"""
        polygons = entry.get("cap:polygon") or []
        if not isinstance(polygons, list):
            polygons = [polygons]
        return any(point_in_polygon(point, parse_polygon(text)) for text in polygons)

    def _entry_emma_ids(self, entry: JSONObject) -> set[str]:
        """The entry's EMMA_IDs, including those its other codes are aliases
        of. Some feeds give areas only as NUTS, FIPS or CISORP codes (France,
        Belgium, Romania, Ireland, Czechia...)."""
        codes = self.emma_ids(entry)
        for geocode in _as_list(entry.get("cap:geocode")):
            if isinstance(geocode, dict):
                emma_id = self._aliases.get((str(geocode.get("valueName")).strip(),
                                             str(geocode.get("value")).strip()))
                if emma_id:
                    codes.add(emma_id)
        return codes

    @staticmethod
    def emma_ids(entry: JSONObject) -> set[str]:
        """The entry's EMMA_ID codes, from its geocodes and, in a legacy Atom
        feed entry, its links: https://meteoalarm.org?geocode=EMMA_ID:FR035
        """
        geocodes = entry.get("cap:geocode") or []
        if not isinstance(geocodes, list):
            geocodes = [geocodes]
        codes = {geocode["value"] for geocode in geocodes
                 if isinstance(geocode, dict) and geocode.get("valueName") == "EMMA_ID"
                 and isinstance(geocode.get("value"), str)}
        links = entry.get("link") or []
        if not isinstance(links, list):
            links = [links]
        for link in links:
            if isinstance(link, dict):
                codes.update(LINK_EMMA_ID.findall(link.get("@href") or ""))
        return codes

    def check_status_code(self, status_code: int) -> None:
        if status_code == 404:
            # MeteoAlarm sometimes briefly returns 404 for valid countries too
            raise WrongCountry(
                f"MeteoAlarm has no feed for country {self.country!r} (404). Check the "
                "name matches feeds.meteoalarm.org; if it does, MeteoAlarm may be "
                "temporarily unavailable"
            )
        _check_status(status_code)


class Meteoalert(_MeteoalertBase):
    """Alerts from MeteoAlarm, fetched with requests. With asyncio, use
    AsyncMeteoalert instead."""

    def get_alert(self) -> JSONObject:
        """The most severe alert for the location, or {} when there is none.

        See get_alerts() for the order.
        """
        alerts = self.get_alerts()
        return alerts[0] if alerts else {}

    def get_alerts(self, include_expired: bool = True) -> list[JSONObject]:
        """Every alert for the location, most severe first.

        Unexpired alerts come first, then the highest awareness level (or CAP
        severity when there is none). Equally ranked alerts keep feed order.

        With include_expired=False, expired alerts are left out. Future
        alerts (not started yet) are kept, so upcoming warnings still show.
        """
        alerts = self._alerts(_parse_feed(self._fetch(self._feed_url())))
        aliases = get_aliases() if self._needs_aliases(alerts) else {}
        return self._ranked(self._matching(alerts, aliases), include_expired)

    def suggest_areas(self, name: str | None = None) -> list[str]:
        """Area names in the country's feed that contain name (by default the
        province), ignoring case: for a name that matches nothing, the whole
        names it may be part of, such as 'Coast and fjords in Rogaland' for
        'Rogaland'. The feed only lists areas that have a warning, so an empty
        list doesn't mean the name is wrong."""
        alerts = self._alerts(_parse_feed(self._fetch(self._feed_url())))
        return self._suggested_areas(alerts, name)

    def _fetch(self, url: str) -> str:
        """The feed's text, raising WrongCountry for a 404"""
        response = _request(url, read_timeout=FEED_TIMEOUT)
        self.check_status_code(response.status_code)
        return _decode(response.content, url)

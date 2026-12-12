"""AsyncMeteoalert and async_update_geocodes(), on the fixtures of test_meteoalarmapi.py"""

import asyncio
import inspect
import sys
import unittest
from unittest import mock

import aiohttp
from aiohttp.client_proto import ResponseHandler
from aioresponses import aioresponses
from aioresponses import core as aioresponses_core
from yarl import URL

import meteoalarmapi
from meteoalarmapi import (
    AsyncMeteoalert,
    ServerError,
    UnexpectedError,
    WrongCountry,
    async_update_geocodes,
)
from meteoalarmapi import meteoalert as core
from meteoalarmapi.aio import async_get_aliases
from meteoalarmapi.meteoalert import ALIASES_FALLBACK, GEOCODES_FALLBACK, GEOCODES_LISTING

from .test_meteoalarmapi import (
    ALIASES_URL,
    BELFAST,
    FEED,
    FIXTURE_TIMES,
    FRANCE,
    GEOCODES_FILES,
    LISTING,
    MULTIPLE,
    UK_CODES,
    FixtureMixin,
    clock,
    fixture_identifiers,
    identifiers,
    read,
)

NEWEST = GEOCODES_FILES + "master/MeteoAlarm_Geocodes_2026_07_31.json"


# aioresponses 0.7.9 predates aiohttp 3.14, which added a required
# stream_writer argument to ClientResponse and asserts when a mocked body over
# 64 KB pauses reading (ireland_sample.json is 300 KB). These two patches do
# what the open fixes pnuckowski/aioresponses#288 and #292 do; drop them once
# a release has them (pnuckowski/aioresponses#289).
class _ClientResponse(aiohttp.ClientResponse):
    def __init__(self, *args, **kwargs):
        if "stream_writer" in inspect.signature(aiohttp.ClientResponse).parameters:
            kwargs.setdefault("stream_writer", mock.Mock(output_size=0))
        super().__init__(*args, **kwargs)


def _stream_reader(loop=None):
    # A limit big enough that feeding a fixture never pauses reading
    return aiohttp.StreamReader(ResponseHandler(loop=loop), limit=2 ** 30, loop=loop)


def mock_http():
    """aioresponses, patched for aiohttp 3.14 (see above)"""
    patches = [mock.patch.object(aioresponses_core, "ClientResponse", _ClientResponse),
               mock.patch.object(aioresponses_core, "stream_reader_factory", _stream_reader)]
    return patches, aioresponses()


def setUpModule():
    # No waiting before the retry after a 5xx; test_server_error_retried checks the delay
    patcher = mock.patch("meteoalarmapi.meteoalert.RETRY_DELAY", 0)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def calls(m, url):
    """How many GET requests were made for url"""
    return len(m.requests.get(("GET", URL(url)), []))


class TestAsyncMeteoalert(FixtureMixin, unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        patches, self.m = mock_http()
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.m.start()
        self.addCleanup(self.m.stop)
        self.session = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.session.close()

    def respond(self, url, repeat=True, **kwargs):
        """Answer GETs for url (a string or pattern). The first route that
        matches a request answers it."""
        self.m.get(url, repeat=repeat, **kwargs)

    def meteo(self, *args, **kwargs):
        return AsyncMeteoalert(*args, session=self.session, **kwargs)

    def use_feed(self, country, fixture):
        self.respond(FEED + country, body=read(fixture + ".json"))
        self.set_clock(FIXTURE_TIMES[fixture])

    def use_aliases(self):
        self.respond(GEOCODES_LISTING, payload=LISTING)
        self.respond(ALIASES_URL, body=read("aliases_sample.csv"))

    async def test_get_alert(self):
        self.use_feed("united-kingdom", "uk_sample")
        data = await self.meteo("United-Kingdom", "Northern Ireland").async_get_alert()
        self.assertEqual(data["event"], "Yellow ice warning")

    async def test_retrieve_alert_by_code(self):
        self.use_feed("ireland", "ireland_sample")
        self.assertGreater(len(await self.meteo("Ireland", "EI25").async_get_alert()), 0)
        self.assertEqual(await self.meteo("Ireland", "FAKE").async_get_alert(), {})

    async def test_language(self):
        self.use_feed("france", "france_sample")
        self.use_aliases()

        data = await self.meteo("France", "Haute Savoie", "fr-FR").async_get_alert()
        self.assertEqual(data["language"], "fr-FR")
        self.assertGreater(len(await self.meteo("France", "FR822").async_get_alert()), 0)
        # the EMMA_ID a NUTS3 code is an alias of, as a province or from geocodes
        self.assertGreater(len(await self.meteo("France", "fr033").async_get_alert()), 0)
        meteo = self.meteo("France", geocodes={"codes": ["FR035"], "known": ["FR035"]})
        self.assertEqual(len(await meteo.async_get_alerts()), 2)
        self.assertTrue(meteo.geocodes_outdated)
        # downloaded once and kept
        self.assertEqual(calls(self.m, ALIASES_URL), 1)

    async def test_get_alerts_order(self):
        self.use_feed("united-kingdom", "uk_multiple_sample")
        meteo = self.meteo("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            events = [a["event"] for a in await meteo.async_get_alerts()]
        # of the two equal yellows, the wind has started and the rain hasn't
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning", "Yellow rain warning"])

        with clock("2026-10-25T16:00:00"):
            events = [a["event"] for a in await meteo.async_get_alerts()]
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning", "Yellow rain warning"])
        with clock("2026-10-25T16:00:00"):
            alert = await meteo.async_get_alert()
        self.assertEqual(alert["awareness_level"], "3; Orange; Severe")

    async def test_get_alerts_without_expired(self):
        self.use_feed("united-kingdom", "uk_multiple_sample")
        meteo = self.meteo("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-25T16:00:00"):
            events = [a["event"] for a in await meteo.async_get_alerts(include_expired=False)]
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning"])
        with clock("2026-10-26T12:00:00"):
            self.assertEqual(await meteo.async_get_alerts(include_expired=False), [])
            self.assertEqual(len(await meteo.async_get_alerts()), 3)
        # 48 hours after they expire they're left out
        with clock("2026-10-27T21:00:00"):
            self.assertEqual(await meteo.async_get_alerts(), [])
            self.assertEqual(await meteo.async_suggest_areas("Highlands"), [])

    async def test_green_and_expired_on_request(self):
        self.use_feed("united-kingdom", "uk_multiple_sample")
        with clock("2026-10-30T12:00:00"):
            meteo = self.meteo("United-Kingdom", "Highlands & Eilean Siar")
            self.assertEqual(await meteo.async_get_alerts(), [])
            meteo = self.meteo("United-Kingdom", "Highlands & Eilean Siar",
                               expired_max_age=None, include_green=True)
            self.assertEqual(len(await meteo.async_get_alerts()), 3)
            self.assertEqual((meteo.include_green, meteo.expired_max_age), (True, None))

    async def test_cap_message_fields(self):
        self.use_feed("united-kingdom", "uk_multiple_sample")
        with clock("2026-10-24T12:00:00"):
            alert = await self.meteo("United-Kingdom", "Highlands & Eilean Siar").async_get_alert()
        self.assertEqual(alert["identifier"], MULTIPLE["amber_wind"])
        self.assertEqual(alert["message_type"], "Update")
        self.assertEqual(alert["sent"], "2026-10-24T07:42:59+00:00")

    async def test_unexpected_responses(self):
        """A 200 that isn't a feed raises UnexpectedError, as with Meteoalert"""
        meteo = self.meteo("United-Kingdom", "Highlands & Eilean Siar")
        self.respond(FEED + "united-kingdom", body="<html><body>Back soon</body></html>",
                     repeat=False)
        with self.assertRaisesRegex(UnexpectedError, "not JSON"):
            await meteo.async_get_alerts()
        self.respond(FEED + "united-kingdom", body='{"error": "maintenance"}', repeat=False)
        with self.assertRaisesRegex(UnexpectedError, "no list of warnings"):
            await meteo.async_suggest_areas()
        self.respond(FEED + "united-kingdom", body=b'{"warnings": ["\xff\xfe"]}', repeat=False)
        with self.assertRaisesRegex(UnexpectedError, "not UTF-8"):
            await meteo.async_get_alerts()
        self.respond(FEED + "united-kingdom", body='{"warnings": []}', repeat=False)
        self.assertEqual(await meteo.async_get_alerts(), [])

    async def test_feed_not_found(self):
        self.respond(FEED + "atlantis", status=404)
        with self.assertRaisesRegex(WrongCountry, "'atlantis'.*temporarily unavailable"):
            await self.meteo("Atlantis", "Somewhere").async_get_alert()
        # Only a 5xx is retried
        self.assertEqual(calls(self.m, FEED + "atlantis"), 1)

    async def test_server_error(self):
        self.respond(FEED + "poland", status=500, body="simulated server error")
        with self.assertRaises(ServerError):
            await self.meteo("Poland", "Krakow").async_get_alert()
        # Tried twice: the first 500 is retried once
        self.assertEqual(calls(self.m, FEED + "poland"), 2)

    async def test_server_error_retried(self):
        """A 5xx is retried once, RETRY_DELAY seconds later, as with Meteoalert"""
        self.respond(FEED + "united-kingdom", status=500, body="Internal Server Error",
                     repeat=False)
        self.use_feed("united-kingdom", "uk_multiple_sample")
        meteo = self.meteo("United-Kingdom", "Highlands & Eilean Siar")
        with clock("2026-10-24T12:00:00"), \
                mock.patch("meteoalarmapi.meteoalert.RETRY_DELAY", 2), \
                mock.patch("meteoalarmapi.aio.asyncio.sleep") as sleep:
            self.assertEqual((await meteo.async_get_alert())["event"], "Amber wind warning")
        self.assertEqual(sleep.await_args_list, [mock.call(2)])
        self.assertEqual(calls(self.m, FEED + "united-kingdom"), 2)

    async def test_server_not_reachable(self):
        # aioresponses refuses the connection for a URL it doesn't know
        with self.assertRaisesRegex(UnexpectedError, "Connection refused"):
            await self.meteo("Poland", "Krakow").async_get_alert()

    async def test_timeout(self):
        self.respond(FEED + "poland", exception=asyncio.TimeoutError())
        with self.assertRaisesRegex(UnexpectedError, "TimeoutError"):
            await self.meteo("Poland", "Krakow").async_get_alert()

    async def test_requests_use_timeout(self):
        self.use_feed("france", "france_sample")
        self.use_aliases()
        await self.meteo("France", "FR035").async_get_alerts()
        # the feed, the listing and the aliases file; the feed may take a
        # minute to start (Germany's)
        timeouts = {str(url): call.kwargs["timeout"]
                    for (_, url), calls in self.m.requests.items() for call in calls}
        self.assertEqual(len(timeouts), 3)
        for url, timeout in timeouts.items():
            read = 60 if url == FEED + "france" else 10
            self.assertEqual((timeout.sock_connect, timeout.sock_read), (10, read), url)
            self.assertIsNone(timeout.total)
        # the caller's session is left open
        self.assertFalse(self.session.closed)

    async def test_point_match(self):
        self.use_feed("norway", "norway_sample")

        async def events(lat, lon, province=None):
            meteo = self.meteo("Norway", province, latitude=lat, longitude=lon)
            return sorted(a["headline"].split(",")[2].strip() if "," in a["headline"]
                          else a["event"] for a in await meteo.async_get_alerts())

        self.assertEqual(await events(58.970, 5.733), ["Coast and fjords in Rogaland"])
        self.assertEqual(await events(59.668, 9.650), ["Flood"])
        self.assertEqual(await events(63.430, 10.395), [])
        self.assertEqual(await events(60.392, 5.324, "Coast and fjords in Rogaland"),
                         ["Coast and fjords in Hordaland", "Coast and fjords in Rogaland"])

    async def test_alert_listed_once(self):
        self.use_feed("norway", "norway_sample")
        alerts = await self.meteo("Norway", "deler av Østlandet").async_get_alerts()
        self.assertEqual([a["event"] for a in alerts], ["Flood"])

    async def test_suggest_areas(self):
        self.use_feed("norway", "norway_sample")
        meteo = self.meteo("Norway", "Rogaland")
        self.assertEqual(await meteo.async_suggest_areas(), ["Coast and fjords in Rogaland"])
        self.assertEqual(await meteo.async_suggest_areas("coast and fjords"),
                         ["Coast and fjords in Hordaland", "Coast and fjords in Rogaland"])

    async def test_partial_name(self):
        self.use_feed("norway", "norway_sample")
        meteo = self.meteo("Norway", "Rogaland")
        self.assertEqual(await meteo.async_get_alerts(), [])
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Coast and fjords in Rogaland"])

        meteo = self.meteo("Norway", "Rogaland", partial=True)
        self.assertEqual([a["event"] for a in await meteo.async_get_alerts()],
                         ["High water level"])
        self.assertEqual(meteo.partial_areas, ["Coast and fjords in Rogaland"])

    async def test_geocode_match(self):
        self.use_feed("united-kingdom", "uk_sample")

        meteo = self.meteo("United-Kingdom", latitude=BELFAST[0], longitude=BELFAST[1])
        self.assertEqual(await meteo.async_get_alerts(), [])
        self.assertFalse(meteo.geocodes_outdated)

        meteo = self.meteo("United-Kingdom", geocodes={"codes": ["UK108"], "known": UK_CODES})
        self.assertEqual(identifiers(await meteo.async_get_alerts()),
                         fixture_identifiers("uk_sample", "a4647d38", "bca9d20a"))
        self.assertFalse(meteo.geocodes_outdated)

        meteo = self.meteo("United-Kingdom",
                           geocodes={"codes": ["UK108"], "known": UK_CODES[:-1]})
        self.assertEqual(len(await meteo.async_get_alerts()), 2)
        self.assertTrue(meteo.geocodes_outdated)

    async def test_geocodes_match_aliases(self):
        self.use_feed("france", "france_sample")
        self.use_aliases()
        meteo = self.meteo("France", geocodes={"codes": ["FR035"], "known": FRANCE})
        self.assertEqual(identifiers(await meteo.async_get_alerts()),
                         fixture_identifiers("france_sample", ""))
        self.assertFalse(meteo.geocodes_outdated)

    async def test_get_aliases(self):
        """async_get_aliases() shares the download with get_aliases()"""
        self.use_aliases()
        with clock("2026-10-29T12:00:00"):
            aliases = await async_get_aliases(self.session)
        self.assertEqual(aliases[("NUTS3", "FR718")], "FR035")
        self.assertIs(core._aliases["map"], aliases)
        with clock("2026-10-30T11:00:00"):
            self.assertIs(core.get_aliases(), aliases)
        self.assertEqual(calls(self.m, ALIASES_URL), 1)

        # a day later the listing is read again; if it fails, they're kept
        self.m.clear()
        self.respond(GEOCODES_LISTING, status=503)
        with clock("2026-10-31T12:00:00"):
            self.assertIs(await async_get_aliases(self.session), aliases)

    async def test_get_aliases_without_listing(self):
        self.respond(GEOCODES_LISTING, status=503)
        ref, name = ALIASES_FALLBACK
        pinned = f"{GEOCODES_FILES}{ref}/{name}"
        self.respond(pinned, status=503, repeat=False)
        self.respond(pinned, status=503, repeat=False)
        with self.assertRaises(ServerError):
            await async_get_aliases(self.session)
        self.respond(pinned, body=read("aliases_sample.csv"))
        self.assertEqual((await async_get_aliases(self.session))[("FIPS", "EI04")], "IE007")

    def test_session_required(self):
        self.assertRaises(TypeError, AsyncMeteoalert, "Norway", "Oslo")
        self.assertRaises(ValueError, AsyncMeteoalert, "Norway", session=self.session)

    async def test_update_geocodes(self):
        self.respond(GEOCODES_LISTING, payload=LISTING)
        self.respond(NEWEST, body=read("geocodes_sample.json"))

        with clock("2026-10-29T12:00:00"):
            geocodes = await async_update_geocodes(self.session, *BELFAST)
        self.assertEqual(geocodes["codes"], ["UK108"])
        self.assertEqual(geocodes["version"], "MeteoAlarm_Geocodes_2026_07_31.json")
        self.assertEqual(geocodes["checked"], "2026-10-29T12:00:00+00:00")
        self.assertEqual(calls(self.m, NEWEST), 1)

        # within a month nothing is fetched, unless outdated and a day has passed
        self.m.requests.clear()
        with clock("2026-11-20T12:00:00"):
            self.assertIs(await async_update_geocodes(self.session, *BELFAST, geocodes), geocodes)
        with clock("2026-10-29T18:00:00"):
            self.assertIs(await async_update_geocodes(self.session, *BELFAST, geocodes,
                                                      outdated=True), geocodes)
        self.assertEqual(self.m.requests, {})

        # after that only the listing is read while the version is the same
        with clock("2026-10-31T12:00:00"):
            checked = await async_update_geocodes(self.session, *BELFAST, geocodes, outdated=True)
        self.assertEqual(checked["checked"], "2026-10-31T12:00:00+00:00")
        self.assertEqual(calls(self.m, GEOCODES_LISTING), 1)
        self.assertEqual(calls(self.m, NEWEST), 0)

        # a different point downloads the file again, whatever its age
        with clock("2026-10-29T12:05:00"):
            moved = await async_update_geocodes(self.session, 51.48, -3.18, geocodes)
        self.assertEqual(moved["codes"], ["UK117"])
        self.assertEqual(calls(self.m, NEWEST), 1)

    async def test_update_geocodes_new_version(self):
        newer = GEOCODES_FILES + "master/MeteoAlarm_Geocodes_2026_11_30.json"
        self.respond(GEOCODES_LISTING,
                     payload=LISTING + [{"path": "MeteoAlarm_Geocodes_2026_11_30.json"}])
        self.respond(newer, body=read("geocodes_sample.json"))
        geocodes = {"codes": ["UK108"], "known": UK_CODES, "latitude": BELFAST[0],
                    "longitude": BELFAST[1], "version": "MeteoAlarm_Geocodes_2026_07_31.json",
                    "checked": "2026-10-29T12:00:00+00:00"}
        with clock("2026-12-01T12:00:00"):
            updated = await async_update_geocodes(self.session, *BELFAST, geocodes)
        self.assertEqual(updated["version"], "MeteoAlarm_Geocodes_2026_11_30.json")
        self.assertEqual(calls(self.m, newer), 1)

    async def test_update_geocodes_without_listing(self):
        self.respond(GEOCODES_LISTING, status=503)
        ref, name = GEOCODES_FALLBACK
        self.respond(f"{GEOCODES_FILES}{ref}/{name}", body=read("geocodes_sample.json"))

        # a first setup falls back to the pinned version
        with clock("2026-11-01T12:00:00"):
            geocodes = await async_update_geocodes(self.session, *BELFAST)
        self.assertEqual(geocodes["codes"], ["UK108"])

        # a later check raises, so the caller keeps what it has
        with clock("2027-01-01T12:00:00"), self.assertRaises(ServerError):
            await async_update_geocodes(self.session, *BELFAST, geocodes)

    async def test_update_geocodes_bad_listing(self):
        geocodes = {"latitude": BELFAST[0], "longitude": BELFAST[1],
                    "checked": "2026-01-01T12:00:00+00:00"}
        self.respond(GEOCODES_LISTING, payload=[{"path": "README.md"}], repeat=False)
        with self.assertRaisesRegex(UnexpectedError, "no geocodes file"):
            await async_update_geocodes(self.session, *BELFAST, geocodes)
        self.respond(GEOCODES_LISTING, body="<html>")
        with self.assertRaisesRegex(UnexpectedError, "Unexpected geocodes listing"):
            await async_update_geocodes(self.session, *BELFAST, geocodes)

    async def test_update_geocodes_bad_file(self):
        self.respond(GEOCODES_LISTING, payload=LISTING)
        self.respond(NEWEST, body="<html>", repeat=False)
        with self.assertRaises(UnexpectedError):
            await async_update_geocodes(self.session, *BELFAST)
        self.respond(NEWEST, body='{"features": [{"type": "Feature", ')
        with self.assertRaises(UnexpectedError):
            await async_update_geocodes(self.session, *BELFAST)


class TestWithoutAiohttp(unittest.TestCase):

    def test_import_error(self):
        """Without the [async] extra, the sync API works and the async one says
        what to install"""
        aio = sys.modules.pop("meteoalarmapi.aio")
        delattr(meteoalarmapi, "aio")
        try:
            with mock.patch.dict(sys.modules, {"aiohttp": None}):
                self.assertIs(meteoalarmapi.Meteoalert, meteoalarmapi.meteoalert.Meteoalert)
                with self.assertRaisesRegex(ImportError, r"meteoalarmapi\[async\]"):
                    meteoalarmapi.AsyncMeteoalert  # noqa: B018
        finally:
            sys.modules["meteoalarmapi.aio"] = aio
            meteoalarmapi.aio = aio

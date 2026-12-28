import copy
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests_mock

from meteoalarmapi import Meteoalert, ServerError, UnexpectedError, WrongCountry
from meteoalarmapi import meteoalert as core
from meteoalarmapi.meteoalert import (
    ALIASES_FALLBACK,
    GEOCODES_FALLBACK,
    GEOCODES_LISTING,
    get_aliases,
    parse_aliases,
    parse_polygon,
    point_in_geometry,
    point_in_polygon,
    resolve_geocodes,
    update_geocodes,
)

# The JSON feeds (*_sample.json) were converted from legacy Atom feeds and
# the CAP documents they linked to, saved on the dates in FIXTURE_TIMES: each
# alert is its CAP document with the areas of the Atom entries that linked to
# it. Their NUTS3 and FIPS codes stay as the JSON API gives them, and
# aliases_sample.csv maps them to the EMMA_IDs the Atom links named.
FEED = "https://feeds.meteoalarm.org/api/v1/warnings/feeds-"
# A time when each fixture's warnings were current, as they're left out 48
# hours after they expire
FIXTURE_TIMES = {
    "uk_sample": "2022-12-07T12:00:00",
    "ireland_sample": "2022-12-08T06:00:00",
    "france_sample": "2022-12-07T12:00:00",
    "norway_sample": "2026-10-26T06:00:00",
    "uk_multiple_sample": "2026-10-24T12:00:00",
    "uk_ice_sample": "2026-11-15T20:00:00",
}
# uk_multiple_sample.json (Highlands & Eilean Siar, 24 Oct 2026) lists, in feed order:
MULTIPLE = {
    "yellow_rain": "2.49.0.0.826.0.GB_261024083936_25f1a2cf.v1.0.R",
    "amber_wind": "2.49.0.0.826.0.GB_261024074259_34b39a5a.v2.0.W",
    "yellow_wind": "2.49.0.0.826.0.GB_261024074242_6bbbf7de.v3.0.W",
}
# norway_sample.json (26 Oct 2026) has no provinces, only area polygons: high
# water in Rogaland and Hordaland, and a flood with two areas.
# geocodes_sample.json is a made-up excerpt of MeteoAlarm's geocodes file in
# the same format: boxes for Northern Ireland (UK108), Wales (UK117, with a
# hole and Anglesey as a second polygon), Haute Savoie (FR718), a Lithuanian
# county with a municipality inside it (LT001, LT049), as the real file has,
# and two Irish areas whose codes don't all start with the country (EI04, IE001).
BELFAST = (54.597, -5.930)
UK_CODES = ["UK101", "UK102", "UK103", "UK104", "UK105", "UK107", "UK108", "UK109",
            "UK110", "UK111", "UK112", "UK113", "UK114", "UK115", "UK117"]
GEOCODES_FILES = "https://gitlab.com/meteoalarm-pm-group/documents/-/raw/"
ALIASES = "MeteoAlarm_Geocodes-Aliases_2026_11_13.csv"
ALIASES_URL = GEOCODES_FILES + "master/" + ALIASES
LISTING = [{"path": "MeteoAlarm_CAP_Profile_v2.0.pdf"},
           {"path": ALIASES},
           {"path": "MeteoAlarm_Geocodes_2026_02_20.json"},
           {"path": "MeteoAlarm_Geocodes_2026_07_31.json"},
           {"path": "README.md"}]
FRANCE = ["FR029", "FR032", "FR033", "FR034", "FR035", "FR036"]


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def clock(text):
    return mock.patch("meteoalarmapi.meteoalert._utcnow", return_value=utc(text))


def file_path(file_name):
    return os.path.join(os.path.dirname(__file__), file_name)


def read(file_name):
    with open(file_path(file_name), encoding="utf-8") as fixture:
        return fixture.read()


def feed(fixture):
    return json.loads(read(fixture + ".json"))


def identifiers(alerts):
    return sorted(alert["identifier"] for alert in alerts)


def fixture_identifiers(fixture, *uuids):
    """The identifiers of a fixture's alerts, by the start of their uuid"""
    return sorted(w["alert"]["identifier"] for w in feed(fixture)["warnings"]
                  if w["uuid"].startswith(uuids))


def entries(fixture):
    """Every area of a fixture's alerts, as the matching methods take them"""
    return [entry for w in feed(fixture)["warnings"]
            for entry in Meteoalert._entries(w["alert"])]


def warning(event="Wind warning", level="2; yellow; Moderate", area="Wales",
            expires="2026-10-25T12:00:00+00:00", identifier="test-1", **info):
    """A JSON feed warning with one info, for tests that build their own feed"""
    return {"alert": {
        "identifier": identifier, "msgType": "Alert", "sent": "2026-10-24T08:00:00+00:00",
        "info": [{"language": "en-GB", "event": event, "expires": expires,
                  "parameter": [{"valueName": "awareness_level", "value": level}],
                  "area": [{"areaDesc": area}], **info}]}}


def setUpModule():
    # No waiting before the retry after a 5xx; test_server_error_retried checks the delay
    patcher = mock.patch("meteoalarmapi.meteoalert.RETRY_DELAY", 0)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class FixtureMixin:
    """Registering a fixture's feed sets the clock to when it was current"""

    def setUp(self):
        # Each test downloads the aliases afresh
        core._aliases.clear()
        self.addCleanup(core._aliases.clear)

    def set_clock(self, text):
        patcher = clock(text)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestMeteoalert(FixtureMixin, unittest.TestCase):

    def use_feed(self, m, country, fixture):
        m.get(FEED + country, text=read(fixture + ".json"))
        self.set_clock(FIXTURE_TIMES[fixture])

    def use_aliases(self, m):
        m.get(GEOCODES_LISTING, json=LISTING)
        return m.get(ALIASES_URL, text=read("aliases_sample.csv"))

    @requests_mock.mock()
    def test_get_alert(self, m):
        self.use_feed(m, "united-kingdom", "uk_sample")
        data = Meteoalert("United-Kingdom", "Northern Ireland").get_alert()
        self.assertEqual(type(data), dict)
        self.assertEqual(data["event"], "Yellow ice warning")
        # one request for the whole feed
        self.assertEqual(m.call_count, 1)

    @requests_mock.mock()
    def test_wrong_country_name(self, m):
        # MeteoAlarm answers an unknown country with a 404. Mocked, so the
        # tests don't depend on MeteoAlarm being up.
        m.get(FEED + "wrong_country_name", status_code=404)
        meteo = Meteoalert("wrong_country_name", "some_city", "some-lang")
        self.assertRaises(WrongCountry, meteo.get_alert)

    @requests_mock.mock()
    def test_retrieve_alert_by_code(self, m):
        self.use_feed(m, "ireland", "ireland_sample")
        # the feed's own FIPS code
        self.assertGreater(len(Meteoalert("Ireland", "EI25").get_alert()), 0)
        self.assertEqual(Meteoalert("Ireland", "FAKE").get_alert(), {})
        # neither looks like an EMMA_ID, so the aliases weren't needed
        self.assertEqual(m.call_count, 2)

        # Cork's EMMA_ID, IE007, is an alias of its FIPS code EI04
        self.use_aliases(m)
        self.assertEqual(len(Meteoalert("Ireland", "IE007").get_alerts()), 6)

    @requests_mock.mock()
    def test_lookup_by_code_and_area_name(self, m):
        self.use_feed(m, "france", "france_sample")
        aliases = self.use_aliases(m)

        self.assertGreater(len(Meteoalert("France", "Haute Savoie").get_alert()), 0)
        # a name doesn't need the aliases
        self.assertEqual(aliases.call_count, 0)
        # the French localised version
        data = Meteoalert("France", "Haute Savoie", "fr-FR").get_alert()
        self.assertEqual(data["language"], "fr-FR")
        # by area code: the feed's NUTS3 code, or the EMMA_ID it's an alias of
        # (Hautes Alpes is both), ignoring case
        for code in ("FR822", "FR033", "fr033", " fr822 "):
            data = Meteoalert("France", code, "fr-FR").get_alerts()
            self.assertEqual(len(data), 2, code)
        self.assertEqual(Meteoalert("France", "FAKE").get_alert(), {})
        # downloaded once and kept
        self.assertEqual(aliases.call_count, 1)

    def test_province_matches_whole_area(self):
        """A province matches a whole area in areaDesc, not part of another
        name (meteoalert-api#31), and names with brackets match themselves"""
        def matches(province, area_desc):
            entry = {"cap:areaDesc": area_desc}
            return Meteoalert("Spain", province).is_location_match(entry, province)

        uk = "Central, Tayside & Fife | Grampian | SW Scotland, Lothian Borders | Wales"
        for province, area_desc in [
            ("Savoie", "Savoie"),
            ("haute savoie", "Haute Savoie"),
            (" Ceuta ", "Ceuta"),
            ("Grampian", uk),
            ("SW Scotland, Lothian Borders", uk),
            ("Central, Tayside & Fife", uk),
            ("Kainuu", "Pohjois-Savo, Pohjois-Karjala, Kainuu"),
            ("Kraj Vysočina", "Kraj Vysočina (Moravské Budějovice, Telč)"),
            ("Telč", "Kraj Vysočina (Moravské Budějovice, Telč)"),
            ("Graz (Stadt)", "Graz (Stadt)"),
            ("Stadt Frankfurt (Oder)", "Stadt Frankfurt (Oder)"),
            ("Linz", "Linz (Land)"),
        ]:
            self.assertTrue(matches(province, area_desc), (province, area_desc))

        for province, area_desc in [
            ("Porto", "Porto Santo"),
            ("Savoie", "Haute Savoie"),
            ("Ceuta", "Costa - Ceuta"),
            ("Este de La Palma", "Oeste de La Palma"),
            ("Feldkirch", "Feldkirchen"),
            ("Scotland", uk),
            ("Rogaland", "Coast and fjords in Rogaland"),
            ("Graz (Stadt)", "Graz (Land)"),
            (".*", "Wales"),
            ("", "Wales"),
            ("Wales", None),
        ]:
            self.assertFalse(matches(province, area_desc), (province, area_desc))

    def test_province_not_part_of_another(self):
        """france_sample.json warns both Savoie and Haute Savoie"""
        areas = entries("france_sample")

        def matching(province):
            meteo = Meteoalert("France", province)
            return {entry["cap:areaDesc"] for entry in areas
                    if meteo.is_location_match(entry, province)}

        self.assertEqual(matching("Savoie"), {"Savoie"})
        self.assertEqual(matching("Haute Savoie"), {"Haute Savoie"})

    @requests_mock.mock()
    def test_names_in_any_language(self, m):
        """The JSON feed names each area in every language of the alert"""
        alert = warning(area="Flushing")
        dutch = copy.deepcopy(alert["alert"]["info"][0])
        dutch.update(language="nl-NL", event="Windwaarschuwing", area=[{"areaDesc": "Vlissingen"}])
        alert["alert"]["info"].append(dutch)
        m.get(FEED + "netherlands", json={"warnings": [alert]})
        self.set_clock("2026-10-24T12:00:00")

        for province, language, event in (("Flushing", "en-GB", "Wind warning"),
                                          ("vlissingen", "en-GB", "Wind warning"),
                                          ("Vlissingen", "nl-NL", "Windwaarschuwing")):
            data = Meteoalert("Netherlands", province, language).get_alert()
            self.assertEqual(data["event"], event, province)
        self.assertEqual(Meteoalert("Netherlands", "x").suggest_areas("ING"),
                         ["Flushing", "Vlissingen"])

    @requests_mock.mock()
    def test_green_and_long_expired_left_out(self, m):
        """The JSON feed keeps green warnings (level 1: no warning) and about
        five days of expired ones. The legacy Atom feed listed no green ones
        and expired ones for 24 to 48 hours."""
        m.get(FEED + "spain", json={"warnings": [
            warning("Green fog", "1; green; Minor", identifier="green"),
            warning("Yellow fog", "2; yellow; Moderate", identifier="yellow"),
            warning("Old fog", "2; yellow; Moderate", identifier="old",
                    expires="2026-10-23T11:59:59+00:00"),
            warning("Wind", identifier="no level", parameter=[]),
            # repeated in the feed
            warning("Yellow fog", "2; yellow; Moderate", identifier="yellow"),
        ]})
        meteo = Meteoalert("Spain", "Wales")
        with clock("2026-10-25T11:00:00"):
            self.assertEqual([a["identifier"] for a in meteo.get_alerts()],
                             ["yellow", "no level", "old"])
            self.assertEqual(meteo.suggest_areas("wal"), ["Wales"])
        with clock("2026-10-27T11:59:59"):
            self.assertEqual(len(meteo.get_alerts()), 2)
        with clock("2026-10-27T12:00:00"):
            self.assertEqual(meteo.get_alerts(), [])
            self.assertEqual(meteo.suggest_areas("wal"), [])

    @requests_mock.mock()
    def test_green_and_expired_on_request(self, m):
        """include_green=True keeps green alerts, ranked below any other;
        expired_max_age sets how long expired ones are kept, None for all"""
        m.get(FEED + "spain", json={"warnings": [
            warning("Green fog", "1; green; Minor", identifier="green"),
            warning("Wind", identifier="no level", parameter=[]),
            warning("Old fog", identifier="old", expires="2026-10-20T12:00:00+00:00"),
        ]})
        with clock("2026-10-25T11:00:00"):
            meteo = Meteoalert("Spain", "Wales", include_green=True)
            self.assertEqual([a["identifier"] for a in meteo.get_alerts()], ["no level", "green"])
            self.assertEqual(meteo.get_alert()["identifier"], "no level")

            meteo = Meteoalert("Spain", "Wales", expired_max_age=None)
            self.assertEqual([a["identifier"] for a in meteo.get_alerts()], ["no level", "old"])
            self.assertEqual(meteo.get_alerts(include_expired=False)[0]["identifier"],
                             "no level")
            self.assertEqual(len(meteo.get_alerts(include_expired=False)), 1)

            meteo = Meteoalert("Spain", "Wales", expired_max_age=timedelta(days=4))
            self.assertEqual(len(meteo.get_alerts()), 1)
            meteo = Meteoalert("Spain", "Wales", expired_max_age=timedelta(days=5),
                               include_green=True)
            self.assertEqual([a["identifier"] for a in meteo.get_alerts()],
                             ["no level", "green", "old"])
            self.assertEqual(meteo.suggest_areas("wal"), ["Wales"])

    @requests_mock.mock()
    def test_odd_warnings_skipped(self, m):
        m.get(FEED + "spain", json={"warnings": [
            None, {"uuid": "x"}, {"alert": "text"}, {"alert": {"identifier": "no info"}},
            {"alert": {"info": [None, "text"]}}, warning(identifier="ok")]})
        with clock("2026-10-25T12:00:00"):
            self.assertEqual([a["identifier"] for a in Meteoalert("Spain", "Wales").get_alerts()],
                             ["ok"])

    @requests_mock.mock()
    def test_suggest_areas(self, m):
        self.use_feed(m, "norway", "norway_sample")
        meteo = Meteoalert("Norway", "Rogaland")
        # by default for the province, which matches nothing as part of a name
        self.assertEqual(meteo.suggest_areas(), ["Coast and fjords in Rogaland"])
        self.assertEqual(meteo.suggest_areas("COAST AND FJORDS"),
                         ["Coast and fjords in Hordaland", "Coast and fjords in Rogaland"])
        self.assertEqual(meteo.suggest_areas("Trøndelag"), [])
        self.assertEqual(meteo.suggest_areas("  "), [])

    @requests_mock.mock()
    def test_partial_name(self, m):
        """A partial name matches nothing, but partial_areas lists the areas
        containing it, and partial=True matches them too"""
        self.use_feed(m, "norway", "norway_sample")
        meteo = Meteoalert("Norway", "Rogaland")
        self.assertEqual(meteo.get_alerts(), [])
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Coast and fjords in Rogaland"])

        meteo = Meteoalert("Norway", "rogaland", partial=True)
        alerts = meteo.get_alerts()
        self.assertEqual([a["event"] for a in alerts], ["High water level"])
        self.assertEqual(identifiers(alerts), fixture_identifiers("norway_sample", "ef68e1fd"))
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Coast and fjords in Rogaland"])

        meteo = Meteoalert("Norway", "Coast and fjords", partial=True)
        self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertEqual(meteo.partial_areas,
                         ["Coast and fjords in Hordaland", "Coast and fjords in Rogaland"])

    @requests_mock.mock()
    def test_whole_name_not_partial(self, m):
        """A whole name is matched and not listed in partial_areas; an area
        containing it still is"""
        self.use_feed(m, "norway", "norway_sample")
        meteo = Meteoalert("Norway", " Coast and fjords in Rogaland ", partial=True)
        self.assertEqual(len(meteo.get_alerts()), 1)
        self.assertTrue(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, [])

        self.use_feed(m, "france", "france_sample")
        meteo = Meteoalert("France", "Savoie")
        meteo.get_alerts()
        self.assertTrue(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Haute Savoie"])

    @requests_mock.mock()
    def test_partial_without_province(self, m):
        """With only a point, there's no name to match part of"""
        self.use_feed(m, "norway", "norway_sample")
        meteo = Meteoalert("Norway", latitude=58.970, longitude=5.733, partial=True)
        self.assertEqual([a["event"] for a in meteo.get_alerts()], ["High water level"])
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, [])

    @requests_mock.mock()
    def test_suggested_areas_match(self, m):
        """Each suggestion is a whole area, so it matches as the province, even
        in the UK's lists with commas inside names"""
        self.use_feed(m, "united-kingdom", "uk_multiple_sample")
        areas = entries("uk_multiple_sample")
        suggestions = Meteoalert("United-Kingdom", "x").suggest_areas("s")
        self.assertIn("Tayside & Fife", suggestions)
        self.assertIn("Highlands & Eilean Siar", suggestions)
        self.assertEqual(len(suggestions), len({s.casefold() for s in suggestions}))
        for area in suggestions:
            meteo = Meteoalert("United-Kingdom", area)
            self.assertTrue(any(meteo.is_location_match(e, area) for e in areas), area)

    @requests_mock.mock()
    def test_timeouts(self, m):
        """Every request has a timeout for connecting and each read; reading
        the feed may take a minute to start (Germany's)"""
        self.use_feed(m, "france", "france_sample")
        self.use_aliases(m)
        Meteoalert("France", "FR035").get_alerts()
        self.assertEqual({r.url: r.timeout for r in m.request_history}, {
            FEED + "france": (10, 60),
            GEOCODES_LISTING: (10, 10),
            ALIASES_URL: (10, 10),
        })

    def test_server_not_reachable(self):
        meteo = Meteoalert("poland", "krakow", "en-US")
        meteo.endpoint = "https://simulate-dns-problem-with-meteo.zzzzzz/{0}"
        self.assertRaises(UnexpectedError, meteo.get_alert)

    def test_server_error(self):
        with requests_mock.mock() as m:
            m.get(requests_mock.ANY, status_code=500, text="simulated server error")
            meteo = Meteoalert("wrong_country_name", "some_city", "some-lang")
            self.assertRaises(ServerError, meteo.get_alert)
            # Tried twice: the first 500 is retried once
            self.assertEqual(m.call_count, 2)

    @requests_mock.mock()
    def test_most_severe_alert(self, m):
        self.use_feed(m, "united-kingdom", "uk_multiple_sample")
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            data = meteo.get_alert()
        self.assertEqual(data["event"], "Amber wind warning")
        self.assertEqual(data["severity"], "Severe")

    @requests_mock.mock()
    def test_get_alerts_order(self, m):
        self.use_feed(m, "united-kingdom", "uk_multiple_sample")
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            events = [a["event"] for a in meteo.get_alerts()]
        # of the two equal yellows, the wind has started and the rain hasn't
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning", "Yellow rain warning"])

        with clock("2026-10-25T16:00:00"):
            events = [a["event"] for a in meteo.get_alerts()]
        # yellow rain expired at 15:00
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning", "Yellow rain warning"])

    @requests_mock.mock()
    def test_get_alerts_without_expired(self, m):
        self.use_feed(m, "united-kingdom", "uk_multiple_sample")
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            events = [a["event"] for a in meteo.get_alerts(include_expired=False)]
        # future alerts are kept: rain and amber wind only start at 20:00
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning", "Yellow rain warning"])

        with clock("2026-10-25T16:00:00"):
            events = [a["event"] for a in meteo.get_alerts(include_expired=False)]
        # yellow rain expired at 15:00
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning"])

        with clock("2026-10-26T12:00:00"):
            self.assertEqual(meteo.get_alerts(include_expired=False), [])
            # by default expired alerts are still returned
            self.assertEqual(len(meteo.get_alerts()), 3)
        # until 48 hours after they expire: yellow rain at 15:00 on the 27th
        with clock("2026-10-27T16:00:00"):
            self.assertEqual(len(meteo.get_alerts()), 2)

    @requests_mock.mock()
    def test_single_language_parameters(self, m):
        """UK alerts have one info; its parameters used to be dropped. A field
        CAP allows several of, given as a list of one, reads as text."""
        self.use_feed(m, "united-kingdom", "uk_multiple_sample")
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            data = meteo.get_alert()
        self.assertEqual(data["awareness_level"], "3; Orange; Severe")
        self.assertEqual(data["awareness_type"], "1; Wind")
        self.assertEqual(data["category"], "Met")
        self.assertNotIn("area", data)

    @requests_mock.mock()
    def test_equal_alerts_order(self, m):
        """Equally severe alerts: started ones first, then the earliest onset,
        whatever the feed's order and time zones"""
        warnings = [
            warning(identifier="tomorrow", onset="2026-10-25T00:00:00+02:00"),
            warning(identifier="tonight", onset="2026-10-24T20:30:00+00:00"),
            warning(identifier="also tonight", onset="2026-10-24T20:30:00+00:00"),
            warning(identifier="started", onset="2026-10-24T11:00:00+00:00"),
            warning(identifier="sent at 8"),
            warning(identifier="amber", level="3; orange; Severe",
                    onset="2026-10-25T06:00:00+00:00"),
        ]
        for feed_order in (warnings, warnings[::-1]):
            m.get(FEED + "spain", json={"warnings": feed_order})
            with clock("2026-10-24T12:00:00"):
                alerts = Meteoalert("Spain", "Wales").get_alerts()
            self.assertEqual([a["identifier"] for a in alerts],
                             ["amber", "sent at 8", "started", "tonight", "also tonight",
                              "tomorrow"])

    def test_expired_alert_not_preferred(self):
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        expired_amber = {"event": "Amber wind warning", "severity": "Severe",
                         "awareness_level": "3; Orange; Severe",
                         "expires": "2026-10-24T10:00:00+00:00"}
        current_yellow = {"event": "Yellow rain warning", "severity": "Moderate",
                          "expires": "2026-10-25T15:00:00+00:00"}

        with clock("2026-10-24T12:00:00"):
            ranked = max([expired_amber, current_yellow], key=meteo.alert_rank)
        self.assertIs(ranked, current_yellow)

    def test_is_expired(self):
        with clock("2026-10-24T12:00:00"):
            self.assertTrue(Meteoalert.is_expired("2026-10-24T11:59:59+00:00"))
            self.assertFalse(Meteoalert.is_expired("2026-10-24T12:30:00+00:00"))
            # 13:30 at +02:00 is 11:30 UTC
            self.assertTrue(Meteoalert.is_expired("2026-10-24T13:30:00+02:00"))
            self.assertTrue(Meteoalert.is_expired("2026-10-24T11:00:00Z"))
            self.assertFalse(Meteoalert.is_expired(None))
            self.assertFalse(Meteoalert.is_expired("not a date"))

    @requests_mock.mock()
    def test_server_error_retried(self, m):
        """MeteoAlarm returns brief, random 500s: a 5xx is retried once,
        RETRY_DELAY seconds later"""
        m.get(FEED + "united-kingdom",
              [{"status_code": 500, "text": "Internal Server Error"},
               {"text": read("uk_multiple_sample.json")}])
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        with clock("2026-10-24T12:00:00"), \
                mock.patch("meteoalarmapi.meteoalert.RETRY_DELAY", 2), \
                mock.patch("meteoalarmapi.meteoalert.time.sleep") as sleep:
            self.assertEqual(meteo.get_alert()["event"], "Amber wind warning")
        self.assertEqual(sleep.call_args_list, [mock.call(2)])
        self.assertEqual(m.call_count, 2)

    @requests_mock.mock()
    def test_unexpected_feed(self, m):
        """A 200 that isn't a feed, such as a maintenance page or a cut-off
        download, raises UnexpectedError, not a parser's own exception"""
        url = FEED + "united-kingdom"
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        cases = {
            "not JSON": "<html><body>Back soon</body></html>",
            "not JSON: Expecting value": "",
            "not JSON: ": read("uk_multiple_sample.json")[:2000],
            "no list of warnings": '{"error": "maintenance"}',
            "no list of warnings ": "[]",
        }
        for message, text in cases.items():
            m.get(url, text=text)
            with self.assertRaisesRegex(UnexpectedError, message.strip()):
                meteo.get_alerts()
            with self.assertRaisesRegex(UnexpectedError, message.strip()):
                meteo.suggest_areas()

        m.get(url, content=b'{"warnings": ["\xff\xfe"]}')
        with self.assertRaisesRegex(UnexpectedError, "not UTF-8"):
            meteo.get_alerts()

        # a feed without warnings is still fine
        m.get(url, text='{"warnings": []}')
        self.assertEqual(meteo.get_alerts(), [])
        self.assertEqual(meteo.suggest_areas(), [])

    @requests_mock.mock()
    def test_feed_not_found(self, m):
        m.get(FEED + "atlantis", status_code=404)
        with self.assertRaisesRegex(WrongCountry, "'atlantis'.*temporarily unavailable"):
            Meteoalert("Atlantis", "Somewhere").get_alert()
        # Only a 5xx is retried
        self.assertEqual(m.call_count, 1)

    @requests_mock.mock()
    def test_cap_message_fields(self, m):
        """identifier, msgType, references and sent come from the CAP alert"""
        self.use_feed(m, "united-kingdom", "uk_multiple_sample")
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            alerts = {a["event"]: a for a in meteo.get_alerts()}

        amber = alerts["Amber wind warning"]
        self.assertEqual(amber["identifier"], MULTIPLE["amber_wind"])
        self.assertEqual(amber["message_type"], "Update")
        self.assertEqual(amber["references"], "https://www.metoffice.gov.uk/weather/warnings-and-advice/uk-warnings,2.49.0.0.826.0.GB_261023090239_34b39a5a.v1.0.W,2026-10-23T09:02:39+00:00")
        self.assertEqual(amber["sent"], "2026-10-24T07:42:59+00:00")

        rain = alerts["Yellow rain warning"]
        self.assertEqual(rain["message_type"], "Alert")
        self.assertIsNone(rain["references"])

        # each alert can be told apart by its identifier
        self.assertEqual(identifiers(alerts.values()), sorted(MULTIPLE.values()))

    @requests_mock.mock()
    def test_point_match(self, m):
        self.use_feed(m, "norway", "norway_sample")

        def events(lat, lon, province=None):
            # area names, from headlines like "High water level, yellow level, <area>, ..."
            alerts = Meteoalert("Norway", province, latitude=lat, longitude=lon).get_alerts()
            return sorted(a["headline"].split(",")[2].strip() if "," in a["headline"]
                          else a["event"] for a in alerts)

        # Stavanger and Bergen are each in one coastal high water area
        self.assertEqual(events(58.970, 5.733), ["Coast and fjords in Rogaland"])
        self.assertEqual(events(60.392, 5.324), ["Coast and fjords in Hordaland"])
        # Kongsberg is in the flood area
        self.assertEqual(events(59.668, 9.650), ["Flood"])
        # Trondheim is in none of them
        self.assertEqual(events(63.430, 10.395), [])
        # with a province too, alerts matching either are included
        self.assertEqual(events(60.392, 5.324, "Coast and fjords in Rogaland"),
                         ["Coast and fjords in Hordaland", "Coast and fjords in Rogaland"])

    @requests_mock.mock()
    def test_alert_listed_once(self, m):
        """The flood has two areas, both matching, but is one alert"""
        self.use_feed(m, "norway", "norway_sample")
        alerts = Meteoalert("Norway", "deler av Østlandet").get_alerts()
        self.assertEqual([a["event"] for a in alerts], ["Flood"])

    @requests_mock.mock()
    def test_name_and_point_disagree(self, m):
        """uk_ice_sample.json (15 Nov 2026) has one ice warning naming seven
        areas, with a polygon that covers only part of them: northern
        Scotland and the far north of England, not Manchester, Newcastle or
        the Western Isles. A name matches the whole area; a point only the
        polygon, so the two disagree there."""
        self.use_feed(m, "united-kingdom", "uk_ice_sample")

        def events(province=None, point=(None, None)):
            alerts = Meteoalert("United-Kingdom", province, latitude=point[0],
                                longitude=point[1]).get_alerts()
            return [a["event"] for a in alerts]

        ice = ["Yellow ice warning"]
        # name and point agree inside the polygon
        self.assertEqual(events("Highlands & Eilean Siar"), ice)
        self.assertEqual(events(point=(57.895, -5.160)), ice)  # Ullapool
        self.assertEqual(events(point=(54.890, -2.930)), ice)  # Carlisle
        # every named area matches by name
        for area in ("North West England", "North East England", "Grampian",
                     "SW Scotland, Lothian Borders"):
            self.assertEqual(events(area), ice)
        # but not every place in them is inside the polygon
        for point in ((53.480, -2.240),   # Manchester, North West England
                      (54.970, -1.610),   # Newcastle, North East England
                      (58.210, -6.390)):  # Stornoway, Highlands & Eilean Siar
            self.assertEqual(events(point=point), [])
        # with both, either is enough, so the name brings the alert back
        self.assertEqual(events("North West England", (53.480, -2.240)), ice)
        # an area the warning doesn't name matches neither way
        self.assertEqual(events("London & South East England"), [])
        self.assertEqual(events(point=(51.510, -0.130)), [])  # London

    def test_location_required(self):
        self.assertRaises(ValueError, Meteoalert, "Norway")
        self.assertRaises(ValueError, Meteoalert, "Norway", latitude=59.9)
        self.assertRaises(ValueError, Meteoalert, "Norway", "Oslo", longitude=10.7)

    def test_point_in_polygon(self):
        square = parse_polygon("0,0 0,10 10,10 10,0 0,0")
        self.assertTrue(point_in_polygon((5, 5), square))
        self.assertFalse(point_in_polygon((15, 5), square))
        self.assertFalse(point_in_polygon((5, -1), square))
        # an L shape: the notch at (7, 7) is outside
        ell = parse_polygon("0,0 0,10 5,10 5,5 10,5 10,0")
        self.assertTrue(point_in_polygon((2, 8), ell))
        self.assertFalse(point_in_polygon((7, 7), ell))
        self.assertFalse(point_in_polygon((1, 1), parse_polygon("0,0 1,1")))
        self.assertEqual(parse_polygon("1,2 bad 3,4"), [(1.0, 2.0), (3.0, 4.0)])

    def test_point_in_geometry(self):
        # GeoJSON is [lon, lat]
        square = {"type": "Polygon", "coordinates": [[[0, 0], [20, 0], [20, 10], [0, 10], [0, 0]]]}
        self.assertTrue(point_in_geometry((5, 15), square))
        self.assertFalse(point_in_geometry((15, 5), square))
        with_hole = {"type": "Polygon", "coordinates": [
            [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]],
            [[4, 4], [6, 4], [6, 6], [4, 6], [4, 4]]]}
        self.assertTrue(point_in_geometry((2, 2), with_hole))
        self.assertFalse(point_in_geometry((5, 5), with_hole))
        two = {"type": "MultiPolygon", "coordinates": [
            [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
            [[[5, 5], [6, 5], [6, 6], [5, 6], [5, 5]]]]}
        self.assertTrue(point_in_geometry((5.5, 5.5), two))
        self.assertFalse(point_in_geometry((3, 3), two))
        self.assertFalse(point_in_geometry((0.5, 0.5), {"type": "Point", "coordinates": [0.5, 0.5]}))

    def test_resolve_geocodes(self):
        text = read("geocodes_sample.json")
        with clock("2026-10-29T12:00:00"):
            geocodes = resolve_geocodes(*BELFAST, text, "MeteoAlarm_Geocodes_2026_07_31.json")
        self.assertEqual(geocodes, {
            "codes": ["UK108"],
            # every code of the point's country, but not France's
            "known": ["UK108", "UK117"],
            "countries": ["GB"],
            "covered_countries": ["FR", "GB", "IE", "LT"],
            "latitude": BELFAST[0],
            "longitude": BELFAST[1],
            "version": "MeteoAlarm_Geocodes_2026_07_31.json",
            "checked": "2026-10-29T12:00:00+00:00",
        })

        def codes(lat, lon):
            return resolve_geocodes(lat, lon, text, "v")["codes"]
        self.assertEqual(codes(51.48, -3.18), ["UK117"])  # Cardiff
        self.assertEqual(codes(52.25, -4.0), [])  # in Wales's hole
        self.assertEqual(codes(53.3, -4.4), ["UK117"])  # Anglesey
        # a point in no area, such as at sea, knows no codes either
        at_sea = resolve_geocodes(47.0, -5.0, text, "v")
        self.assertEqual(at_sea["known"], [])
        self.assertEqual(at_sea["countries"], [])
        self.assertEqual(at_sea["covered_countries"], ["FR", "GB", "IE", "LT"])

        # EU sources write Greece as EL; callers always get the ISO code
        greek = resolve_geocodes(
            *BELFAST, text.replace('"country": "UK"', '"country": "EL"'), "v")
        self.assertEqual(greek["countries"], ["GR"])
        self.assertEqual(greek["covered_countries"], ["FR", "GR", "IE", "LT"])
        self.assertEqual(greek["known"], ["UK108", "UK117"])

        # Lithuania has municipalities inside counties: warnings for either apply
        self.assertEqual(codes(54.7, 22.5), ["LT001", "LT049"])
        self.assertEqual(codes(55.5, 21.5), ["LT001"])

        # known and countries go by the file's country, not the code's prefix
        dublin = resolve_geocodes(53.35, -6.26, text, "v")
        self.assertEqual(dublin["codes"], ["EI04"])
        self.assertEqual(dublin["known"], ["EI04", "IE001"])
        self.assertEqual(dublin["countries"], ["IE"])

    @requests_mock.mock()
    def test_geocode_match(self, m):
        """uk_sample.json is an older UK feed, with EMMA_IDs and no polygons"""
        self.use_feed(m, "united-kingdom", "uk_sample")

        # without geocodes a point matches nothing here
        meteo = Meteoalert("United-Kingdom", latitude=BELFAST[0], longitude=BELFAST[1])
        self.assertEqual(meteo.get_alerts(), [])
        self.assertFalse(meteo.geocodes_outdated)

        geocodes = {"codes": ["UK108"], "known": UK_CODES}
        meteo = Meteoalert("United-Kingdom", latitude=BELFAST[0], longitude=BELFAST[1],
                           geocodes=geocodes)
        # the two alerts with a Northern Ireland area
        northern_ireland = fixture_identifiers("uk_sample", "a4647d38", "bca9d20a")
        self.assertEqual(identifiers(meteo.get_alerts()), northern_ireland)
        self.assertFalse(meteo.geocodes_outdated)
        # geocodes alone are enough
        self.assertEqual(identifiers(Meteoalert("United-Kingdom", geocodes=geocodes).get_alerts()),
                         northern_ireland)

        # a code in the feed but not in geocodes
        meteo = Meteoalert("United-Kingdom", geocodes={"codes": ["UK108"], "known": UK_CODES[:-1]})
        self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertTrue(meteo.geocodes_outdated)
        # the feed has EMMA_IDs, so the aliases weren't needed
        self.assertEqual(m.call_count, 4)

    @requests_mock.mock()
    def test_geocodes_match_aliases(self, m):
        """france_sample.json gives areas only as NUTS3 codes, as Belgium's,
        Romania's and Bulgaria's feeds do. MeteoAlarm's aliases file maps
        them to EMMA_IDs: Haute Savoie, NUTS3 FR718, is FR035 (#28, #45)"""
        self.use_feed(m, "france", "france_sample")
        aliases = self.use_aliases(m)

        # Haute Savoie is in both alerts
        meteo = Meteoalert("France", geocodes={"codes": ["FR035"], "known": FRANCE})
        self.assertEqual(identifiers(meteo.get_alerts()), fixture_identifiers("france_sample", ""))
        self.assertFalse(meteo.geocodes_outdated)

        # a NUTS3 code isn't an EMMA_ID, so geocodes can't hold one
        meteo = Meteoalert("France", geocodes={"codes": ["FR718"], "known": FRANCE})
        self.assertEqual(meteo.get_alerts(), [])
        # an EMMA_ID that geocodes don't know means they need updating
        meteo = Meteoalert("France", geocodes={"codes": ["FR035"], "known": FRANCE[1:]})
        meteo.get_alerts()
        self.assertTrue(meteo.geocodes_outdated)
        self.assertEqual(aliases.call_count, 1)

    @requests_mock.mock()
    def test_geocodes_match_fips_areas(self, m):
        """ireland_sample.json gives areas as FIPS codes, as part of Ireland's
        feed still does: Cork (FIPS EI04) is EMMA_ID IE007"""
        self.use_feed(m, "ireland", "ireland_sample")
        self.use_aliases(m)
        known = sorted({emma for emma, *_ in (line.split(",") for line in
                                              read("aliases_sample.csv").splitlines()[1:])
                        if emma.startswith("IE")})

        meteo = Meteoalert("Ireland", geocodes={"codes": ["IE007"], "known": known})
        self.assertEqual(identifiers(meteo.get_alerts()), fixture_identifiers(
            "ireland_sample", "1f102fc1", "3a474d6b", "558830a2", "5bb29452", "5e2aaa57",
            "a0ede961"))
        self.assertFalse(meteo.geocodes_outdated)

    @requests_mock.mock()
    def test_aliases_unavailable(self, m):
        """Without the aliases, matching that needs them fails; with an
        earlier download, that is kept"""
        self.use_feed(m, "france", "france_sample")
        m.get(GEOCODES_LISTING, status_code=503)
        ref, name = ALIASES_FALLBACK
        pinned = m.get(f"{GEOCODES_FILES}{ref}/{name}", status_code=503)
        meteo = Meteoalert("France", "FR035")
        self.assertRaises(ServerError, meteo.get_alerts)
        # names still match
        self.assertEqual(len(Meteoalert("France", "Haute Savoie").get_alerts()), 2)

        # the first download falls back to the pinned version
        pinned = m.get(f"{GEOCODES_FILES}{ref}/{name}", text=read("aliases_sample.csv"))
        self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertEqual(pinned.call_count, 1)
        # and is kept when MeteoAlarm can't be reached a day later
        with clock("2022-12-08T13:00:00"):
            self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertEqual(pinned.call_count, 1)

    def test_parse_aliases(self):
        self.assertEqual(parse_aliases("﻿CODE,ALIAS_CODE,ALIAS_TYPE\n"
                                       "BE006,BE35,NUTS2\nCZ03101,3101,CISORP\n,x,y\n"),
                         {("NUTS2", "BE35"): "BE006", ("CISORP", "3101"): "CZ03101"})
        self.assertRaises(UnexpectedError, parse_aliases, "<html>")

    @requests_mock.mock()
    def test_get_aliases(self, m):
        m.get(GEOCODES_LISTING, json=LISTING)
        first = m.get(ALIASES_URL, text="CODE,ALIAS_CODE,ALIAS_TYPE\nFR035,FR718,NUTS3\n")
        with clock("2026-10-29T12:00:00"):
            self.assertEqual(get_aliases(), {("NUTS3", "FR718"): "FR035"})
        # kept for a day
        with clock("2026-10-30T11:59:00"):
            get_aliases()
        self.assertEqual(m.call_count, 2)
        # then the listing is read again, and the same version kept
        with clock("2026-10-30T12:00:00"):
            get_aliases()
        self.assertEqual((m.call_count, first.call_count), (3, 1))

        # a newer version is downloaded
        newer = "MeteoAlarm_Geocodes-Aliases_2026_12_01.csv"
        m.get(GEOCODES_LISTING, json=LISTING + [{"path": newer}])
        m.get(GEOCODES_FILES + "master/" + newer, text="CODE,ALIAS_CODE,ALIAS_TYPE\nFR035,FR718,NUTS3\n"
                                                      "BE006,BE35,NUTS2\n")
        with clock("2026-12-02T12:00:00"):
            self.assertEqual(len(get_aliases()), 2)

        # a bad listing keeps what there is
        m.get(GEOCODES_LISTING, json=[{"path": "README.md"}])
        with clock("2026-12-04T12:00:00"):
            self.assertEqual(len(get_aliases()), 2)
        # without one, the pinned version is tried
        core._aliases.clear()
        self.assertRaises(UnexpectedError, get_aliases)

    def test_emma_ids(self):
        def entry(geocode=None, *hrefs):
            return {"cap:geocode": geocode, "link": [{"@href": href} for href in hrefs]}

        self.assertEqual(Meteoalert.emma_ids(entry({"valueName": "EMMA_ID", "value": "ES098"})),
                         {"ES098"})
        self.assertEqual(Meteoalert.emma_ids(entry(
            {"valueName": "NUTS2", "value": "BE35"},
            "https://meteoalarm.org?geocode=EMMA_ID:BE006",
            "https://feeds.meteoalarm.org/api/v1/warnings/feeds-belgium/1234")), {"BE006"})
        # an EMMA_ID without a value isn't a code, and doesn't break matching
        empty = entry([{"valueName": "EMMA_ID"}, {"valueName": "EMMA_ID", "value": None}])
        self.assertEqual(Meteoalert.emma_ids(empty), set())
        self.assertFalse(Meteoalert("france", "Nord").is_location_match(empty, "Nord"))
        # a single link, and links to other things
        self.assertEqual(Meteoalert.emma_ids({"link": {
            "@href": "https://meteoalarm.org?geocode=EMMA_ID:RO025"}}), {"RO025"})
        self.assertEqual(Meteoalert.emma_ids(entry(
            None, "https://meteoalarm.org?polygon=ef68e1fd,1,0,0", "https://meteoalarm.org")),
            set())
        self.assertEqual(Meteoalert.emma_ids({}), set())

    @requests_mock.mock()
    def test_update_geocodes(self, m):
        m.get(GEOCODES_LISTING, json=LISTING)
        newest = m.get(GEOCODES_FILES + "master/MeteoAlarm_Geocodes_2026_07_31.json",
                       text=read("geocodes_sample.json"))

        # the first call downloads the newest file
        with clock("2026-10-29T12:00:00"):
            geocodes = update_geocodes(*BELFAST)
        self.assertEqual(geocodes["codes"], ["UK108"])
        self.assertEqual(geocodes["version"], "MeteoAlarm_Geocodes_2026_07_31.json")
        self.assertEqual(newest.call_count, 1)

        # within a month nothing is fetched, unless outdated and a day has passed
        m.reset_mock()
        with clock("2026-11-20T12:00:00"):
            self.assertIs(update_geocodes(*BELFAST, geocodes), geocodes)
        with clock("2026-10-29T18:00:00"):
            self.assertIs(update_geocodes(*BELFAST, geocodes, outdated=True), geocodes)
        self.assertFalse(m.called)

        # after that only the listing is read while the version is the same
        with clock("2026-10-31T12:00:00"):
            checked = update_geocodes(*BELFAST, geocodes, outdated=True)
        self.assertEqual(checked["checked"], "2026-10-31T12:00:00+00:00")
        self.assertEqual(checked["codes"], ["UK108"])
        self.assertEqual(m.call_count, 1)
        with clock("2026-12-01T12:00:00"):
            update_geocodes(*BELFAST, geocodes)
        self.assertEqual(newest.call_count, 0)

        # a new version is downloaded
        m.get(GEOCODES_LISTING, json=LISTING + [{"path": "MeteoAlarm_Geocodes_2026_11_30.json"}])
        newer = m.get(GEOCODES_FILES + "master/MeteoAlarm_Geocodes_2026_11_30.json",
                      text=read("geocodes_sample.json"))
        with clock("2026-12-01T12:00:00"):
            self.assertEqual(update_geocodes(*BELFAST, geocodes)["version"],
                             "MeteoAlarm_Geocodes_2026_11_30.json")
        self.assertEqual(newer.call_count, 1)

        # so is one for a different point, whatever its age
        with clock("2026-10-29T12:05:00"):
            moved = update_geocodes(51.48, -3.18, geocodes)
        self.assertEqual(moved["codes"], ["UK117"])

    @requests_mock.mock()
    def test_update_geocodes_without_listing(self, m):
        m.get(GEOCODES_LISTING, status_code=503)
        ref, name = GEOCODES_FALLBACK
        pinned = m.get(f"{GEOCODES_FILES}{ref}/{name}", text=read("geocodes_sample.json"))

        # a first setup falls back to the pinned version
        with clock("2026-11-01T12:00:00"):
            geocodes = update_geocodes(*BELFAST)
        self.assertEqual(geocodes["codes"], ["UK108"])
        self.assertEqual(pinned.call_count, 1)

        # a later check raises, so the caller keeps what it has
        with clock("2027-01-01T12:00:00"):
            self.assertRaises(ServerError, update_geocodes, *BELFAST, geocodes)

        m.get(GEOCODES_LISTING, json=[{"path": "README.md"}])
        with clock("2027-01-01T12:00:00"):
            self.assertRaises(UnexpectedError, update_geocodes, *BELFAST, geocodes)

    @requests_mock.mock()
    def test_update_geocodes_bad_file(self, m):
        m.get(GEOCODES_LISTING, json=LISTING)
        m.get(GEOCODES_FILES + "master/MeteoAlarm_Geocodes_2026_07_31.json", text="<html>")
        self.assertRaises(UnexpectedError, update_geocodes, *BELFAST)
        m.get(GEOCODES_FILES + "master/MeteoAlarm_Geocodes_2026_07_31.json",
              text='{"features": [{"type": "Feature", ')
        self.assertRaises(UnexpectedError, update_geocodes, *BELFAST)


if __name__ == "__main__":
    unittest.main()

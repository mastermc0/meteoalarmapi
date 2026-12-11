import os
import re
import unittest
from datetime import datetime, timezone
from unittest import mock

import requests_mock
import xmltodict

from meteoalarmapi import Meteoalert, ServerError, UnexpectedError, WrongCountry
from meteoalarmapi.meteoalert import (
    GEOCODES_FALLBACK,
    GEOCODES_LISTING,
    parse_polygon,
    point_in_geometry,
    point_in_polygon,
    resolve_geocodes,
    update_geocodes,
)

# uk_multiple_sample.xml (Highlands & Eilean Siar, 24 Oct 2026) lists, in feed order:
MULTIPLE = (
    ("43e42eb0-196b-4fe7-b26e-1e3490954cc9", "yellow_rain"),
    ("ebbdecd5-fa00-40ec-9fa2-a4a5ea13b424", "amber_wind"),
    ("b0e83ff1-0a4b-4f2e-947a-c20b1432417c", "yellow_wind"),
)
# norway_sample.xml (26 Oct 2026) has no provinces, only area polygons: high
# water in Rogaland and Hordaland, and a flood with two entries (two areas).
# Detail files are named by the CAP document's id prefix.
NORWAY = ("ef68e1fd", "7be0d389", "15082db6")
# geocodes_sample.json is a made-up excerpt of MeteoAlarm's geocodes file in
# the same format: boxes for Northern Ireland (UK108), Wales (UK117, with a
# hole and Anglesey as a second polygon), Haute Savoie (FR718), a Lithuanian
# county with a municipality inside it (LT001, LT049), as the real file has,
# and two Irish areas whose codes don't all start with the country (EI04, IE001).
BELFAST = (54.597, -5.930)
UK_CODES = ["UK101", "UK102", "UK103", "UK104", "UK105", "UK107", "UK108", "UK109",
            "UK110", "UK111", "UK112", "UK113", "UK114", "UK115", "UK117"]
GEOCODES_FILES = "https://gitlab.com/meteoalarm-pm-group/documents/-/raw/"
LISTING = [{"path": "MeteoAlarm_CAP_Profile_v2.0.pdf"},
           {"path": "MeteoAlarm_Geocodes_2026_02_20.json"},
           {"path": "MeteoAlarm_Geocodes_2026_07_31.json"},
           {"path": "README.md"}]


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def clock(text):
    return mock.patch("meteoalarmapi.meteoalert._utcnow", return_value=utc(text))


def cap_ids(m):
    """The first 8 characters of each CAP document the mock was asked for"""
    return [r.url.rsplit("/", 1)[-1][:8] for r in m.request_history if "/api/v1/warnings/" in r.url]


def file_path(file_name):
    return os.path.join(os.path.dirname(__file__), file_name)


def read(file_name):
    with open(file_path(file_name), encoding="utf-8") as xml_file:
        return xml_file.read()


def setUpModule():
    # No waiting before the retry after a 5xx; test_server_error_retried checks the delay
    patcher = mock.patch("meteoalarmapi.meteoalert.RETRY_DELAY", 0)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class TestMeteoalert(unittest.TestCase):

    @requests_mock.mock()
    def test_get_alert(self, m):
        m.get("/feeds/meteoalarm-legacy-atom-united-kingdom", text=read("uk_sample.xml"))
        # every matching alert is fetched to rank them
        m.get(re.compile("/api/v1/warnings/feeds-united-kingdom/"),
              text=read("uk_nothern_ireland_sample_detail.xml"))

        data = Meteoalert("United-Kingdom", "Northern Ireland").get_alert()
        self.assertEqual(type(data), dict)
        self.assertGreater(len(data), 0)

    @requests_mock.mock()
    def test_wrong_country_name(self, m):
        # MeteoAlarm answers an unknown country with a 404. Mocked, so the
        # tests don't depend on MeteoAlarm being up.
        m.get("/feeds/meteoalarm-legacy-atom-wrong_country_name", status_code=404)
        meteo = Meteoalert("wrong_country_name", "some_city", "some-lang")
        self.assertRaises(WrongCountry, meteo.get_alert)

    @requests_mock.mock()
    def test_retrieve_alert_by_code(self, m):
        m.get("/feeds/meteoalarm-legacy-atom-ireland", text=read("ireland_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-ireland/"), text=read("ireland_sample_detail.xml"))

        data = Meteoalert("Ireland", "EI25").get_alert()
        self.assertGreater(len(data), 0)

        self.assertEqual(Meteoalert("Ireland", "FAKE").get_alert(), {})

    @requests_mock.mock()
    def test_lookup_by_code_and_area_name(self, m):
        m.get("/feeds/meteoalarm-legacy-atom-france", text=read("france_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-france/"), text=read("france_sample_detail.xml"))

        self.assertGreater(len(Meteoalert("France", "Haute Savoie").get_alert()), 0)
        # the French localised version
        data = Meteoalert("France", "Haute Savoie", "fr-FR").get_alert()
        self.assertEqual(data["language"], "fr-FR")
        # by area code: the feed's NUTS3 code, or the EMMA_ID in the entry's
        # link (Hautes Alpes is both), ignoring case
        for code in ("FR822", "FR033", "fr033", " fr822 "):
            data = Meteoalert("France", code, "fr-FR").get_alerts()
            self.assertEqual(len(data), 2, code)
        self.assertEqual(Meteoalert("France", "FAKE").get_alert(), {})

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
        """france_sample.xml warns both Savoie and Haute Savoie"""
        entries = xmltodict.parse(read("france_sample.xml"))["feed"]["entry"]

        def areas(province):
            meteo = Meteoalert("France", province)
            return {entry["cap:areaDesc"] for entry in entries
                    if meteo.is_location_match(entry, province)}

        self.assertEqual(areas("Savoie"), {"Savoie"})
        self.assertEqual(areas("Haute Savoie"), {"Haute Savoie"})

    @requests_mock.mock()
    def test_suggest_areas(self, m):
        self._register_norway(m)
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
        self._register_norway(m)
        meteo = Meteoalert("Norway", "Rogaland")
        self.assertEqual(meteo.get_alerts(), [])
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Coast and fjords in Rogaland"])

        meteo = Meteoalert("Norway", "rogaland", partial=True)
        self.assertEqual([a["event"] for a in meteo.get_alerts()], ["High water level"])
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Coast and fjords in Rogaland"])
        self.assertEqual(cap_ids(m)[-1:], ["ef68e1fd"])

        meteo = Meteoalert("Norway", "Coast and fjords", partial=True)
        self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertEqual(meteo.partial_areas,
                         ["Coast and fjords in Hordaland", "Coast and fjords in Rogaland"])

    @requests_mock.mock()
    def test_whole_name_not_partial(self, m):
        """A whole name is matched and not listed in partial_areas; an area
        containing it still is"""
        self._register_norway(m)
        meteo = Meteoalert("Norway", " Coast and fjords in Rogaland ", partial=True)
        self.assertEqual(len(meteo.get_alerts()), 1)
        self.assertTrue(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, [])

        m.get("/feeds/meteoalarm-legacy-atom-france", text=read("france_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-france/"), text=read("france_sample_detail.xml"))
        meteo = Meteoalert("France", "Savoie")
        meteo.get_alerts()
        self.assertTrue(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, ["Haute Savoie"])

    @requests_mock.mock()
    def test_partial_without_province(self, m):
        """With only a point, there's no name to match part of"""
        self._register_norway(m)
        meteo = Meteoalert("Norway", latitude=58.970, longitude=5.733, partial=True)
        self.assertEqual([a["event"] for a in meteo.get_alerts()], ["High water level"])
        self.assertFalse(meteo.province_matched)
        self.assertEqual(meteo.partial_areas, [])

    @requests_mock.mock()
    def test_suggested_areas_match(self, m):
        """Each suggestion is a whole area, so it matches as the province, even
        in the UK's lists with commas inside names"""
        self._register_multiple(m)
        feed = read("uk_multiple_sample.xml")
        entries = xmltodict.parse(feed)["feed"]["entry"]
        suggestions = Meteoalert("United-Kingdom", "x").suggest_areas("s")
        self.assertIn("Tayside & Fife", suggestions)
        self.assertIn("Highlands & Eilean Siar", suggestions)
        self.assertEqual(len(suggestions), len({s.casefold() for s in suggestions}))
        for area in suggestions:
            meteo = Meteoalert("United-Kingdom", area)
            self.assertTrue(any(meteo.is_location_match(e, area) for e in entries), area)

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
        self._register_multiple(m)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            data = meteo.get_alert()
        self.assertEqual(data["event"], "Amber wind warning")
        self.assertEqual(data["severity"], "Severe")

    @requests_mock.mock()
    def test_get_alerts_order(self, m):
        self._register_multiple(m)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            events = [a["event"] for a in meteo.get_alerts()]
        # the two yellows rank equally, so keep feed order
        self.assertEqual(events, ["Amber wind warning", "Yellow rain warning", "Yellow wind warning"])

        with clock("2026-10-25T16:00:00"):
            events = [a["event"] for a in meteo.get_alerts()]
        # yellow rain expired at 15:00
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning", "Yellow rain warning"])

    @requests_mock.mock()
    def test_get_alerts_without_expired(self, m):
        self._register_multiple(m)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            events = [a["event"] for a in meteo.get_alerts(include_expired=False)]
        # future alerts are kept: rain and amber wind only start at 20:00
        self.assertEqual(events, ["Amber wind warning", "Yellow rain warning", "Yellow wind warning"])

        with clock("2026-10-25T16:00:00"):
            events = [a["event"] for a in meteo.get_alerts(include_expired=False)]
        # yellow rain expired at 15:00
        self.assertEqual(events, ["Amber wind warning", "Yellow wind warning"])

        with clock("2026-10-26T12:00:00"):
            self.assertEqual(meteo.get_alerts(include_expired=False), [])
            # by default expired alerts are still returned
            self.assertEqual(len(meteo.get_alerts()), 3)

    @requests_mock.mock()
    def test_single_language_parameters(self, m):
        """UK CAP documents have one <info>; its parameters used to be dropped"""
        self._register_multiple(m)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            data = meteo.get_alert()
        self.assertEqual(data["awareness_level"], "3; Orange; Severe")
        self.assertEqual(data["awareness_type"], "1; Wind")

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
    def test_missing_cap_document_skipped(self, m):
        """A warning withdrawn after the feed was read (home-assistant/core#177632)"""
        self._register_multiple(m)
        m.get("/api/v1/warnings/feeds-united-kingdom/" + MULTIPLE[1][0], status_code=404)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            events = [a["event"] for a in meteo.get_alerts()]
        self.assertEqual(events, ["Yellow rain warning", "Yellow wind warning"])

    @requests_mock.mock()
    def test_cap_document_server_error(self, m):
        """Other failures fetching a warning still fail the update"""
        self._register_multiple(m)
        m.get("/api/v1/warnings/feeds-united-kingdom/" + MULTIPLE[1][0], status_code=503)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        self.assertRaises(ServerError, meteo.get_alerts)

    @requests_mock.mock()
    def test_server_error_retried(self, m):
        """MeteoAlarm returns brief, random 500s: a 5xx from the feed or a CAP
        document is retried once, RETRY_DELAY seconds later"""
        self._register_multiple(m)
        m.get("/feeds/meteoalarm-legacy-atom-united-kingdom",
              [{"status_code": 500, "text": "Internal Server Error"},
               {"text": read("uk_multiple_sample.xml")}])
        m.get("/api/v1/warnings/feeds-united-kingdom/" + MULTIPLE[1][0],
              [{"status_code": 503}, {"text": read("uk_multiple_detail_amber_wind.xml")}])
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        with clock("2026-10-24T12:00:00"), \
                mock.patch("meteoalarmapi.meteoalert.RETRY_DELAY", 2), \
                mock.patch("meteoalarmapi.meteoalert.time.sleep") as sleep:
            self.assertEqual(meteo.get_alert()["event"], "Amber wind warning")
        self.assertEqual(sleep.call_args_list, [mock.call(2), mock.call(2)])
        # the feed twice, then the 3 CAP documents and the retried one
        self.assertEqual(m.call_count, 6)

    @requests_mock.mock()
    def test_unexpected_feed(self, m):
        """A 200 that isn't a feed, such as a maintenance page or a cut-off
        download, raises UnexpectedError, not a parser's own exception"""
        feed = "/feeds/meteoalarm-legacy-atom-united-kingdom"
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        cases = {
            "not XML": "<html><body>Back soon<br></body></html>",
            "<html> instead of <feed>": "<html><body>Back soon</body></html>",
            "not XML: no element found": "",
            "not XML: ": read("uk_multiple_sample.xml")[:2000],
        }
        for message, text in cases.items():
            m.get(feed, text=text)
            with self.assertRaisesRegex(UnexpectedError, message):
                meteo.get_alerts()
            with self.assertRaisesRegex(UnexpectedError, message):
                meteo.suggest_areas()

        m.get(feed, content=b"<feed>\xff\xfe</feed>")
        with self.assertRaisesRegex(UnexpectedError, "not UTF-8"):
            meteo.get_alerts()

        # a feed without warnings is still fine
        m.get(feed, text='<feed xmlns="http://www.w3.org/2005/Atom"></feed>')
        self.assertEqual(meteo.get_alerts(), [])
        self.assertEqual(meteo.suggest_areas(), [])

    @requests_mock.mock()
    def test_unexpected_cap_document(self, m):
        self._register_multiple(m)
        cap = "/api/v1/warnings/feeds-united-kingdom/" + MULTIPLE[1][0]
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")
        m.get(cap, text="<alert><info>")
        self.assertRaisesRegex(UnexpectedError, "not XML", meteo.get_alerts)
        m.get(cap, text="<html><body>Back soon</body></html>")
        self.assertRaisesRegex(UnexpectedError, "<html> instead of <alert>", meteo.get_alerts)

    @requests_mock.mock()
    def test_feed_not_found(self, m):
        m.get("/feeds/meteoalarm-legacy-atom-atlantis", status_code=404)
        with self.assertRaisesRegex(WrongCountry, "'atlantis'.*temporarily unavailable"):
            Meteoalert("Atlantis", "Somewhere").get_alert()
        # Only a 5xx is retried
        self.assertEqual(m.call_count, 1)

    @requests_mock.mock()
    def test_cap_message_fields(self, m):
        """identifier, msgType, references and sent come from the CAP <alert>"""
        self._register_multiple(m)
        meteo = Meteoalert("United-Kingdom", "Highlands & Eilean Siar")

        with clock("2026-10-24T12:00:00"):
            alerts = {a["event"]: a for a in meteo.get_alerts()}

        amber = alerts["Amber wind warning"]
        self.assertEqual(amber["identifier"], "2.49.0.0.826.0.GB_261024074259_34b39a5a.v2.0.W")
        self.assertEqual(amber["message_type"], "Update")
        self.assertEqual(amber["references"], "https://www.metoffice.gov.uk/weather/warnings-and-advice/uk-warnings,2.49.0.0.826.0.GB_261023090239_34b39a5a.v1.0.W,2026-10-23T09:02:39+00:00")
        self.assertEqual(amber["sent"], "2026-10-24T07:42:59+00:00")

        rain = alerts["Yellow rain warning"]
        self.assertEqual(rain["message_type"], "Alert")
        self.assertIsNone(rain["references"])

        # each alert can be told apart by its identifier
        self.assertEqual(len({a["identifier"] for a in alerts.values()}), 3)

    @requests_mock.mock()
    def test_point_match(self, m):
        self._register_norway(m)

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
    def test_alert_fetched_once(self, m):
        """The flood has two feed entries (one per area) sharing a CAP document"""
        self._register_norway(m)

        alerts = Meteoalert("Norway", "deler av Østlandet").get_alerts()
        self.assertEqual([a["event"] for a in alerts], ["Flood"])
        cap_requests = [r for r in m.request_history if "15082db6" in r.url]
        self.assertEqual(len(cap_requests), 1)

    @requests_mock.mock()
    def test_name_and_point_disagree(self, m):
        """uk_ice_sample.xml (15 Nov 2026) has one ice warning naming seven
        areas, with a polygon that covers only part of them: northern
        Scotland and the far north of England, not Manchester, Newcastle or
        the Western Isles. A name matches the whole area; a point only the
        polygon, so the two disagree there."""
        m.get("/feeds/meteoalarm-legacy-atom-united-kingdom", text=read("uk_ice_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-united-kingdom/"),
              text=read("uk_ice_sample_detail.xml"))

        def events(province=None, point=(None, None)):
            with clock("2026-11-15T20:00:00"):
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
        self.assertEqual(resolve_geocodes(47.0, -5.0, text, "v")["known"], [])

        # Lithuania has municipalities inside counties: warnings for either apply
        self.assertEqual(codes(54.7, 22.5), ["LT001", "LT049"])
        self.assertEqual(codes(55.5, 21.5), ["LT001"])

        # known goes by the file's country, not the code's prefix
        dublin = resolve_geocodes(53.35, -6.26, text, "v")
        self.assertEqual(dublin["codes"], ["EI04"])
        self.assertEqual(dublin["known"], ["EI04", "IE001"])

    @requests_mock.mock()
    def test_geocode_match(self, m):
        """uk_sample.xml is an older UK feed, with EMMA_IDs and no polygons"""
        m.get("/feeds/meteoalarm-legacy-atom-united-kingdom", text=read("uk_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-united-kingdom/"),
              text=read("uk_nothern_ireland_sample_detail.xml"))

        # without geocodes a point matches nothing here
        meteo = Meteoalert("United-Kingdom", latitude=BELFAST[0], longitude=BELFAST[1])
        self.assertEqual(meteo.get_alerts(), [])
        self.assertFalse(meteo.geocodes_outdated)

        geocodes = {"codes": ["UK108"], "known": UK_CODES}
        m.reset_mock()
        meteo = Meteoalert("United-Kingdom", latitude=BELFAST[0], longitude=BELFAST[1],
                           geocodes=geocodes)
        self.assertEqual(len(meteo.get_alerts()), 2)
        # the two CAP documents with a Northern Ireland entry
        fetched = sorted(r.url.rsplit("/", 1)[-1][:8] for r in m.request_history
                         if "/api/v1/warnings/" in r.url)
        self.assertEqual(fetched, ["a4647d38", "bca9d20a"])
        self.assertFalse(meteo.geocodes_outdated)
        # geocodes alone are enough
        self.assertEqual(len(Meteoalert("United-Kingdom", geocodes=geocodes).get_alerts()), 2)

        # a code in the feed but not in geocodes
        meteo = Meteoalert("United-Kingdom", geocodes={"codes": ["UK108"], "known": UK_CODES[:-1]})
        self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertTrue(meteo.geocodes_outdated)

    @requests_mock.mock()
    def test_geocodes_match_emma_ids_in_links(self, m):
        """france_sample.xml gives areas only as NUTS3 codes, as Belgium's,
        Romania's and Bulgaria's feeds do, but each entry's link names its
        EMMA_ID: https://meteoalarm.org?geocode=EMMA_ID:FR035 (#28)"""
        m.get("/feeds/meteoalarm-legacy-atom-france", text=read("france_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-france/"), text=read("france_sample_detail.xml"))
        france = ["FR029", "FR032", "FR033", "FR034", "FR035", "FR036"]

        # Haute Savoie (NUTS3 FR718) is in both CAP documents
        meteo = Meteoalert("France", geocodes={"codes": ["FR035"], "known": france})
        self.assertEqual(len(meteo.get_alerts()), 2)
        self.assertEqual(sorted(cap_ids(m)), ["04d497d4", "2f32f9f9"])
        self.assertFalse(meteo.geocodes_outdated)

        # a NUTS3 code isn't an EMMA_ID, so geocodes can't hold one
        meteo = Meteoalert("France", geocodes={"codes": ["FR718"], "known": france})
        self.assertEqual(meteo.get_alerts(), [])
        # a link's EMMA_ID that geocodes don't know means they need updating
        meteo = Meteoalert("France", geocodes={"codes": ["FR035"], "known": france[1:]})
        meteo.get_alerts()
        self.assertTrue(meteo.geocodes_outdated)

    @requests_mock.mock()
    def test_geocodes_match_fips_areas(self, m):
        """ireland_sample.xml gives areas as FIPS codes, as part of Ireland's
        feed still does: Cork (FIPS EI04) is EMMA_ID IE007 in its links"""
        m.get("/feeds/meteoalarm-legacy-atom-ireland", text=read("ireland_sample.xml"))
        m.get(re.compile("/api/v1/warnings/feeds-ireland/"), text=read("ireland_sample_detail.xml"))
        entries = xmltodict.parse(read("ireland_sample.xml"))["feed"]["entry"]
        known = sorted(set().union(*(Meteoalert.emma_ids(entry) for entry in entries)))

        meteo = Meteoalert("Ireland", geocodes={"codes": ["IE007"], "known": known})
        self.assertEqual(len(meteo.get_alerts()), 6)
        self.assertEqual(sorted(cap_ids(m)), ["1f102fc1", "3a474d6b", "558830a2",
                                              "5bb29452", "5e2aaa57", "a0ede961"])
        self.assertFalse(meteo.geocodes_outdated)

    def test_emma_ids(self):
        def entry(geocode=None, *hrefs):
            return {"cap:geocode": geocode, "link": [{"@href": href} for href in hrefs]}

        self.assertEqual(Meteoalert.emma_ids(entry({"valueName": "EMMA_ID", "value": "ES098"})),
                         {"ES098"})
        self.assertEqual(Meteoalert.emma_ids(entry(
            {"valueName": "NUTS2", "value": "BE35"},
            "https://meteoalarm.org?geocode=EMMA_ID:BE006",
            "https://feeds.meteoalarm.org/api/v1/warnings/feeds-belgium/1234")), {"BE006"})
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

    @staticmethod
    def _register_norway(m):
        m.get("/feeds/meteoalarm-legacy-atom-norway", text=read("norway_sample.xml"))
        for uuid in NORWAY:
            m.get(re.compile("/api/v1/warnings/feeds-norway/" + uuid),
                  text=read(f"norway_sample_detail_{uuid}.xml"))

    @staticmethod
    def _register_multiple(m):
        m.get("/feeds/meteoalarm-legacy-atom-united-kingdom", text=read("uk_multiple_sample.xml"))
        for uuid, name in MULTIPLE:
            m.get("/api/v1/warnings/feeds-united-kingdom/" + uuid,
                  text=read(f"uk_multiple_detail_{name}.xml"))


if __name__ == "__main__":
    unittest.main()

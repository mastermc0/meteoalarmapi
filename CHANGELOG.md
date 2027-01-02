# Change Log
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](http://keepachangelog.com/)
and this project adheres to [Semantic Versioning](http://semver.org/).

## meteoalarmapi 0.14.0 - 2027-01-02
- Added `AlertTracker`, which tells what changed for a location between two calls to `get_alerts()` or `async_get_alerts()`: alerts that were `issued`, `updated` or `ended`, each as an `AlertChange` (#14). Following CAP `references` isn't enough, since some countries never link an update to the alert it replaces and others send an all-clear and a new alert. In a 48-hour recording of every feed, 38% of the alerts that looked new only replaced another. So an unlinked alert also counts as an update when one for the same hazard and an overlapping time left the feed. Updates that change neither the level nor the times, and repeats of an alert still listed, aren't reported. It makes no requests, and what it knows is JSON-safe, so it can carry on after a restart.
- Added `awareness_level()`, which gives an alert's level as a number, 1 (green) to 4 (red), or `None` for an alert without one (#13).

## meteoalarmapi 0.13.0 - 2026-12-28
- The library has type hints and a `py.typed` marker, so mypy and other type checkers check code that uses it, as Home Assistant's `strict-typing` rule needs. It passes `mypy --strict`, which CI now runs. Alerts and the `update_geocodes()` dict are typed as `dict[str, Any]`, since their keys depend on the feed.
- An area whose `EMMA_ID` geocode has no value, or one that isn't text, is no longer read as a code. Before, it raised `AttributeError` when matching a province.
- `countries` and `covered_countries` from `update_geocodes()` and `async_update_geocodes()` are always ISO 3166 codes, even if MeteoAlarm's geocodes file writes the United Kingdom as `UK` or Greece as `EL`, as EU sources often do: they become `GB` and `GR` (#50). The current file already uses ISO codes, so nothing changes with it.

## meteoalarmapi 0.12.0 - 2026-12-15
- `update_geocodes()` and `async_update_geocodes()` also return `countries`, the codes of the countries whose areas contain the point, and `covered_countries`, those of every country with areas in MeteoAlarm's geocodes file (ISO 3166 codes). Together they tell when a point is likely outside the country whose feed is read. Some countries, such as Switzerland and Sweden, have no areas in the file, so it can't tell for those. A dict stored by an earlier version gets both keys once there's a newer file.

## meteoalarmapi 0.11.0 - 2026-12-12
- Alerts are read from MeteoAlarm's JSON API (`api/v1/warnings/feeds-<country>`) instead of the legacy Atom feed (`feeds/meteoalarm-legacy-atom-<country>`) and one CAP document per alert (#45). The JSON feed has each whole CAP alert, so an update is one request, and on 11 Dec 2026 it failed far less often: 15% of requests against 68% for the Atom feed. The alerts' fields and the exceptions are the same. Both `Meteoalert` and `AsyncMeteoalert` change.
- The JSON feed also lists green warnings (awareness level 1: no warning) and about five days of expired ones. By default both are left out: green ones always, as in the Atom feed, and expired ones 48 hours after they expire (the Atom feed kept them for 24 to 48 hours, until the end of the next day in UTC). Two new keyword-only options on `Meteoalert` and `AsyncMeteoalert` change that: `include_green=True` keeps green alerts, ranked below every other alert, and `expired_max_age` sets how long after expiry an alert is kept (default `EXPIRED_MAX_AGE`, 48 hours; `None` keeps every expired alert the feed has). Both apply to `suggest_areas()` and `partial_areas` too. `include_expired=False` still leaves out all expired alerts.
- Alerts that rank equally no longer keep their order in the feed, which differs between the two feeds: ones that have started come first, then the earliest `onset`. So `get_alert()` can return a different one of several equally severe alerts than before.
- A province name now matches an area's name in any of the warning's languages, such as 'Vlissingen' as well as 'Flushing'. `suggest_areas()` and `partial_areas` list every language's names too.
- The JSON feed gives areas as the national services send them, so France, Belgium, Romania, Bulgaria, Hungary and North Macedonia have NUTS codes, Ireland FIPS codes and Czechia CISORP codes, without the EMMA_ID that the Atom feed's links named. To match these by point or EMMA_ID code, the library downloads MeteoAlarm's aliases file (`MeteoAlarm_Geocodes-Aliases_<date>.csv`, 40 KB, beside the geocodes file) when first needed, keeps it in memory and checks for a newer one daily (`get_aliases()`, `async_get_aliases()`). If it can't be downloaded and there's no earlier copy, that `get_alerts()` raises `ServerError` or `UnexpectedError`. Names, and codes the feed gives directly, never need it. Checked against the Atom feed on 11 Dec 2026: all 1,404 alerts in both feeds got the same EMMA_IDs.
- Reading a country's feed may wait up to `FEED_TIMEOUT` (60) seconds for each read, the first byte included, instead of `TIMEOUT` (10): Germany's JSON feed is 13 MB and took 22–30 seconds to start on 11 Dec 2026. Connecting, and every other request, keep `TIMEOUT`.
- `AsyncMeteoalert` reads the feed in the event loop's default executor, since some countries' feeds are over 10 MB.
- `xmltodict` is no longer a dependency.

## meteoalarmapi 0.10.0 - Released as part of 0.11.0
- A request that gets a 5xx from MeteoAlarm is retried once, `RETRY_DELAY` (2) seconds later, before `ServerError` is raised. MeteoAlarm's servers return brief, random 500s that pass within seconds (#43): measured on 11 Dec 2026, a retry 2 seconds later succeeded for 6 of 9 failed requests. This covers the feed, each CAP document and the geocodes files, in both `Meteoalert` and `AsyncMeteoalert`. Other errors, such as a 404 or a timeout, aren't retried.

## meteoalarmapi 0.9.0 - 2026-11-26
- Added `partial=True` to `Meteoalert` and `AsyncMeteoalert`: a province name then also matches the areas whose names contain it, as before 0.7.0, such as 'Coast and fjords in Rogaland' for 'Rogaland'. It's off by default, so matching is unchanged. It reads the same feed, so it makes no extra requests.
- After `get_alerts()`, `province_matched` is True when an entry matched the province as a whole name or code, and `partial_areas` lists the areas in the feed whose names contain the province, whether or not `partial` is set. With `province_matched` False and `partial_areas` not empty, the name is probably only part of an area name: Home Assistant uses this to raise a repair and keep the warnings until it's fixed. Both `Meteoalert` and `AsyncMeteoalert` change.

## meteoalarmapi 0.8.0 - 2026-11-16
- Points now match feeds that give areas as NUTS or FIPS codes instead of EMMA_IDs: Belgium, Bulgaria, France, Romania, part of Croatia and part of Ireland (#28). Each feed entry's link names its EMMA_ID area (`https://meteoalarm.org?geocode=EMMA_ID:FR035`), and `emma_ids()` now reads it as well as the geocode, so `update_geocodes()` works there unchanged. Before, a point matched nothing in those countries, and in Ireland it missed the areas still given as FIPS codes. `geocodes_outdated` is also set for an unknown EMMA_ID in a link.
- A province given as a code now also matches the EMMA_ID in an entry's link, so `BE006` matches Namur in Belgium's feed, whose geocode is the NUTS2 code `BE35`. Codes now match ignoring case and surrounding spaces, and when an entry has several geocodes.
- Both `Meteoalert` and `AsyncMeteoalert` change.

## meteoalarmapi 0.7.1 - 2026-11-16
- A response that isn't a valid feed or CAP document, such as a maintenance page, an empty or cut-off download, or text that isn't UTF-8, now raises `UnexpectedError`. Before, the XML parser's `ExpatError` or a `UnicodeDecodeError` came through instead, so a caller catching the library's exceptions (as Home Assistant does) missed it. A CAP document whose root isn't `<alert>` also raises, where it used to give an empty alert. Both `Meteoalert` and `AsyncMeteoalert` change, and `update_geocodes()` raises `UnexpectedError` for a geocodes file that isn't UTF-8.

## meteoalarmapi 0.7.0 - 2026-11-12
- **Breaking:** a province name now matches only a whole area in the feed entry's `areaDesc` (ignoring case and spaces), where areas are separated by `,`, `;`, `|` or brackets. Before, the name was a regular expression searched anywhere in `areaDesc`, so 'Porto' also matched 'Porto Santo', 'Ceuta' matched 'Costa - Ceuta' and 'Feldkirch' matched 'Feldkirchen' (meteoalert-api#31): 130 pairs of areas in MeteoAlarm's geocodes file were confused this way. If you used part of a name, such as 'Rogaland' for 'Coast and fjords in Rogaland', use the whole name or the area's EMMA_ID code. Both `Meteoalert` and `AsyncMeteoalert` change.
- Province names with brackets, such as 'Graz (Stadt)' or 'Stadt Frankfurt (Oder)', now match. Before, the brackets were read as regular expression syntax, so 27 areas could never be matched by name.
- Added `suggest_areas()` (`async_suggest_areas()` on `AsyncMeteoalert`): the area names in the country's feed that contain a name, by default the province, such as 'Coast and fjords in Rogaland' for 'Rogaland'. Each one matches when used as the province. Use it to help someone whose partial name no longer matches. The feed only lists areas that have a warning, so an empty list doesn't mean a name is wrong.

## meteoalarmapi 0.6.0 - 2026-11-11
- Added `AsyncMeteoalert` and `async_update_geocodes()`, an asyncio client on aiohttp that takes your `aiohttp.ClientSession` (for Home Assistant, its shared session). It returns the same alerts, ranking and exceptions as `Meteoalert` and fetches the CAP documents concurrently. aiohttp is an optional extra: `pip install "meteoalarmapi[async]"`. The sync `Meteoalert` and `update_geocodes()` are unchanged and don't need it.

## meteoalarmapi 0.5.0 - 2026-11-11
- Added `latitude`/`longitude` to match alerts whose area polygon contains a point, for feeds without provinces such as Norway (meteoalert-api#35). `province` is now optional.
- Added `update_geocodes()` and `Meteoalert(geocodes=...)` to match a point against areas given only as EMMA_ID codes, as most feeds do. It downloads MeteoAlarm's geocodes file once, keeps only the point's codes, and checks for a newer file at most monthly (daily when `geocodes_outdated` is set).

## meteoalarmapi 0.4.0 - 2026-11-11
First release of the maintained fork, published as `meteoalarmapi`.

- Renamed the package to `meteoalarmapi` (`from meteoalarmapi import Meteoalert`)
- `get_alert()` returns the most severe current alert instead of the first match in the feed
- Added `get_alerts()`, which returns every matching alert, most severe first
- `get_alerts(include_expired=False)` leaves out expired alerts, which some feeds keep for a while; future alerts are kept
- Fixed CAP parameters (awareness_level, awareness_type, ...) being dropped for single-language feeds
- Alerts include the CAP message fields `identifier`, `message_type`, `references` and `sent`
- Alerts with several feed entries (per language or area) are fetched and returned once
- A warning whose CAP document has gone (404/410) is skipped instead of raising `WrongCountry`, and the feed's 404 message mentions that MeteoAlarm may be temporarily unavailable (home-assistant/core#177632)
- Dropped Python 2 and versions older than 3.10; packaging moved to pyproject.toml
- Releases are built and published to PyPI by GitHub Actions

## 0.3.1 - 2024-02-07
###
- Match provinces by their EMMA_ID code as well as by name

## 0.0.1 - 2019-04-29
###
- Initial release

## 0.1.6 - 2019-07-12
###
- Fix issue with xml to look also over attributes.

## 0.1.7 - 2020-01-21
###
- Handle feed with one entry

## 0.1.8 - 2021-06-02
###
This is a breaking version, please modify your country!!!
It's now possible to add all european country that is on the website on
meteoalarm.org.

- Change the api from meteoalarm.eu to meteoalarm.orge

## 0.1.9 - 2021-06-07
###
Several (bug) fixes

- Add timeout for the api to meteoalarm


## 0.2.0 - 2021-06-07
###
Bump to version 0.2.0

## 0.3.0 - 2022-07-27
###
Bug fix

- Thank @attila123456 to fix the fetching bug

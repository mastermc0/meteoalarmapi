# meteoalarmapi

![PyPI](https://img.shields.io/pypi/v/meteoalarmapi.svg?style=for-the-badge)

An unofficial Python wrapper for [MeteoAlarm.org](https://meteoalarm.org) (European weather alerts), which can be used to check whether a given province in your country currently has a weather alert.

This is a maintained fork of [meteoalertapi](https://github.com/rolfberkenbosch/meteoalert-api) by Rolf Berkenbosch, which has had no releases since February 2024. It keeps the same `Meteoalert` class and alert fields. See [What changed from meteoalertapi](#what-changed-from-meteoalertapi).

## Installation

```console
pip install meteoalarmapi
```

## Code example

```python
from meteoalarmapi import Meteoalert

# Find your country and province on https://meteoalarm.org/ or https://feeds.meteoalarm.org/
# The province is the area's whole name as the feed gives it, in any of the
# warning's languages (ignoring case), or its code. Part of a name doesn't
# match: 'Savoie' isn't 'Haute Savoie'.
meteo = Meteoalert('united-kingdom', 'Highlands & Eilean Siar')

# The most severe current alert, or {} when there is none
print(meteo.get_alert())

# Every alert for the province, most severe first
for alert in meteo.get_alerts():
    print(alert['event'], alert['severity'], alert['onset'], alert['expires'])

# Whole area names in the feed containing some text, such as
# ['Coast and fjords in Rogaland'] for 'Rogaland'. The feed only lists areas
# that have a warning now, so an empty list doesn't mean a name is wrong.
print(Meteoalert('norway', 'Rogaland').suggest_areas())

# Also match the areas whose names contain the province, as before 0.7.0.
# After get_alerts(), partial_areas lists those areas, and province_matched
# says whether the province matched as a whole name or code.
meteo = Meteoalert('norway', 'Rogaland', partial=True)
print(meteo.get_alerts(), meteo.province_matched, meteo.partial_areas)
```

Some countries, such as Norway, don't name provinces in their feed and only give each alert's area as a polygon. For those, give a latitude and longitude instead. You get the alerts whose area contains that point:

```python
meteo = Meteoalert('norway', latitude=60.392, longitude=5.324)  # Bergen
print(meteo.get_alerts())
```

This works for any feed that includes polygons, including the UK's. With both a province and a point, you get alerts matching either.

Most other feeds, such as Spain's and Germany's, give each area only as an EMMA_ID code. Some, such as France's, Belgium's and Czechia's, give a NUTS, FIPS or other national code instead; MeteoAlarm's aliases file maps each of those to its EMMA_ID, so they work the same way. To match those by point too, look up the point's EMMA_ID area once with `update_geocodes()`, store what it returns, and pass it in:

```python
from meteoalarmapi import update_geocodes

geocodes = update_geocodes(37.626, -0.997)  # Cartagena: downloads MeteoAlarm's area outlines once
meteo = Meteoalert('spain', latitude=37.626, longitude=-0.997, geocodes=geocodes)
print(meteo.get_alerts())

# later, e.g. once a day: only checks for a newer file, and downloads it if there is one
geocodes = update_geocodes(37.626, -0.997, geocodes, outdated=meteo.geocodes_outdated)
```

The area outlines are MeteoAlarm's geocodes file (33 MB), which `update_geocodes()` downloads from [MeteoAlarm's Redistribution Hub](https://meteoalarm.org/en/live/page/redistribution-hub) and doesn't keep. What it returns is small and JSON-safe: the point's codes, the other codes in its country, the countries whose areas contain it (`countries`), every country with areas in the file (`covered_countries`), and the file version. If `covered_countries` has the feed's country but `countries` has only others, the point is likely in another country. Later calls read MeteoAlarm's file listing (a few KB) once a month, or once a day when `geocodes_outdated` says the feed had a code it didn't know, and download again only when there's a newer file. `get_alerts()` itself never downloads it.

The aliases file (40 KB, from the same place) is downloaded only when it's needed: when you match by point or by an EMMA_ID code such as `FR035`, in a country whose feed gives some areas only as other codes. It's kept in memory and checked for a newer version once a day. If MeteoAlarm can't be reached, the copy already downloaded is used; without one, that `get_alerts()` raises `ServerError` or `UnexpectedError`. Matching by name never needs it.

Each alert also has the CAP message fields `identifier`, `message_type` (`Alert`, `Update` or `Cancel`), `references` and `sent`, so you can follow a warning across updates and tell when one is cancelled.

Alerts are read from MeteoAlarm's JSON API (`feeds.meteoalarm.org/api/v1/warnings/feeds-<country>`), one request per update. By default green warnings (awareness level 1, meaning no warning) are left out, and so are warnings that expired more than 48 hours ago. Expired warnings within those 48 hours are returned; pass `include_expired=False` to leave them out too. Future alerts, which haven't started yet, are kept:

```python
for alert in meteo.get_alerts(include_expired=False):
    print(alert['event'], alert['onset'], alert['expires'])

# Also green alerts, ranked below every other, and every expired alert the
# feed still has (about five days), or those that expired within a day
from datetime import timedelta
meteo = Meteoalert('spain', 'Ibiza', include_green=True, expired_max_age=None)
meteo = Meteoalert('spain', 'Ibiza', expired_max_age=timedelta(days=1))
```

Alerts are ranked with current ones first, then by awareness level (`awareness_level`, e.g. `3; Orange; Severe`), then by CAP severity. Between alerts that rank equally, ones that have started come first, then the earliest `onset`.

`awareness_level()` gives an alert's level as a number: 1 green (no warning), 2 yellow, 3 orange or 4 red, or `None` for an alert without one:

```python
from meteoalarmapi import awareness_level

awareness_level(meteo.get_alert())  # 3 for '3; Orange; Severe'
```

## New, updated and ended alerts

`AlertTracker` tells what changed between two updates, for example to send one notification per warning. Keep one for each location and pass it every result of `get_alerts()`:

```python
from meteoalarmapi import AlertTracker

tracker = AlertTracker()
tracker.update(meteo.get_alerts())  # the first time there's nothing to compare with: []

# later, e.g. every 5 minutes
for change in tracker.update(meteo.get_alerts()):
    print(change.type, change.alert['event'])  # 'issued', 'updated' or 'ended'
    if change.type == 'updated':
        print('was', change.previous['awareness_level'])
```

Many countries don't link an update to the alert it replaces, so an alert also counts as an update when one for the same hazard and an overlapping time has just left the feed. That's a judgement and can be wrong now and then. Updates that change neither the level nor the times aren't reported, nor are repeats of an alert that's still listed. `tracker.known` is a JSON-safe list of the current alerts: store it, and pass it to `AlertTracker(known)` to carry on after a restart.

## asyncio

`AsyncMeteoalert` is the same client for asyncio, on [aiohttp](https://docs.aiohttp.org/). Install it with the `async` extra:

```console
pip install "meteoalarmapi[async]"
```

It takes the same arguments as `Meteoalert`, plus an `aiohttp.ClientSession` that you own (it's never closed for you), and returns the same alerts, in the same order, with the same exceptions:

```python
import aiohttp
from meteoalarmapi import AsyncMeteoalert, async_update_geocodes

async with aiohttp.ClientSession() as session:
    meteo = AsyncMeteoalert('norway', latitude=60.392, longitude=5.324, session=session)
    alert = await meteo.async_get_alert()
    alerts = await meteo.async_get_alerts(include_expired=False)

    # update_geocodes(), with the session first
    geocodes = await async_update_geocodes(session, 37.626, -0.997)
```

Reading the feed (over 10 MB for some countries) and the geocodes file runs in the event loop's default executor, so it doesn't block the loop. In Home Assistant, pass `async_get_clientsession(hass)` as the session. The sync `Meteoalert` stays, unchanged, and doesn't need aiohttp.

## What changed from meteoalertapi

- The package is now imported as `meteoalarmapi` instead of `meteoalertapi`.
- `get_alert()` returns the most severe current alert. Before, it returned the first match in the feed, so a yellow warning could hide an amber one.
- New `get_alerts()` returns every matching alert, most severe first.
- `get_alerts(include_expired=False)` leaves out expired alerts, which feeds keep for a while. Future alerts are kept.
- Alerts come from MeteoAlarm's JSON API instead of the legacy Atom feed and a CAP document per alert: one request instead of many, and far fewer server errors. By default green (no warning) alerts and those that expired over 48 hours ago are left out (the Atom feed had no green ones and kept expired ones for 24 to 48 hours); `include_green` and `expired_max_age` keep them. Area names match in any of the warning's languages (0.11.0).
- Alerts can be matched by a latitude and longitude inside the alert's area, for feeds without provinces (meteoalert-api#35) (0.5.0).
- Points also match areas given only as EMMA_ID codes, using MeteoAlarm's geocodes file downloaded once by `update_geocodes()` (0.5.0).
- An asyncio client, `AsyncMeteoalert`, on aiohttp with a session you pass in (`pip install "meteoalarmapi[async]"`) (0.6.0).
- A province name must match a whole area name in the feed, not just part of one, so 'Porto' no longer gets the alerts for 'Porto Santo' (meteoalert-api#31). Names with brackets, such as 'Graz (Stadt)', now match. Before, the name was used as a regular expression. `suggest_areas()` lists the whole names in the feed that contain a partial one (0.7.0). `partial=True` brings back matching part of a name, when asked for (0.9.0).
- Points and EMMA_ID codes also match feeds that give areas as NUTS, FIPS or other codes, such as France's, Belgium's, Romania's and Czechia's, using the EMMA_ID in each entry's link (0.8.0), then MeteoAlarm's aliases file (0.11.0).
- `awareness_level`, `awareness_type` and the other CAP parameters are now included for feeds with a single language, such as the UK's. Before, they were silently dropped.
- An alert listed several times in the feed (once per language or area) is returned only once.
- A 5xx from MeteoAlarm is retried once, 2 seconds later, since its servers return brief, random 500s (0.10.0).
- Each alert includes the CAP `identifier`, `message_type`, `references` and `sent`.
- `AlertTracker` tells which alerts are new, updated or ended since the last update (0.14.0).
- Python 3.10 or newer is required.
- Type hints and a `py.typed` marker, checked with `mypy --strict` (0.13.0).

## Changelog

See the [CHANGELOG](./CHANGELOG.md) file.

## License

MIT. Original work copyright (c) 2018 Rolf Berkenbosch.

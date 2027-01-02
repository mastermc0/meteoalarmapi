# meteoalarmapi

A Python wrapper for MeteoAlarm's JSON API (`feeds.meteoalarm.org/api/v1/warnings/feeds-<country>`), which gives each warning as a whole CAP alert (0.11.0; before, the legacy Atom feeds and the CAP documents they linked to). A maintained fork of [meteoalertapi](https://github.com/rolfberkenbosch/meteoalert-api), meant for Home Assistant's `meteoalarm` integration. Maintainers: @mastermc0 and @jjprz.

## Layout
- `meteoalarmapi/meteoalert.py`: the library and the sync client. `Meteoalert(country, province=None, language="en-GB", latitude=None, longitude=None)` (the location arguments are 0.5.0), with `get_alert()` (most severe, or `{}`), `get_alerts()` (all, ranked) and `suggest_areas()` (0.7.0: the feed's area names that contain a partial name). A province matches only a whole area name in `areaDesc` or an EMMA_ID code, ignoring case (0.7.0; before, it was a regex searched anywhere). Matching, CAP parsing and ranking live in `_MeteoalertBase`, which does no I/O.
- `meteoalarmapi/aio.py`: the asyncio client (0.6.0). `AsyncMeteoalert(..., session=...)` with `async_get_alert()`/`async_get_alerts()`/`async_suggest_areas()`, and `async_update_geocodes(session, ...)`, on aiohttp. It reuses `_MeteoalertBase` and the pure geocodes helpers, so only the HTTP layer differs. `meteoalarmapi/__init__.py` imports it lazily, so the sync API works without aiohttp.
- `meteoalarmapi/changes.py`: `AlertTracker` (0.14.0), which tells what was `issued`, `updated` or `ended` between two results of `get_alerts()`, for Home Assistant's event entity. No I/O, and shared by both clients.
- `tests/`: pytest with `requests_mock` (sync) and `aioresponses` (async, `test_async.py`, with a small aiohttp 3.14 shim to drop once aioresponses releases pnuckowski/aioresponses#288 and #292). Fixtures are JSON feeds (`*_sample.json`) converted from real Atom feeds and CAP documents, plus `aliases_sample.csv`; registering one sets the clock to when it was current (`FIXTURE_TIMES`), since alerts 48 hours past expiry are dropped. Patch `_utcnow` to fix the clock; never depend on today's date. Clear `meteoalert._aliases` between tests (`FixtureMixin` does).

## Checks
```bash
pip install -e ".[test]" ruff
ruff check .
mypy
pytest tests
```
CI runs all three on Python 3.10–3.14 (`.github/workflows/tests.yml`).

`python scripts/sweep_geocodes.py` checks point matching against MeteoAlarm's live geocodes file, aliases file and every country feed, and whether `ALIASES_FALLBACK` pins the newest aliases file. It needs the network, so it isn't in CI: run it before a release and when MeteoAlarm publishes a new geocodes or aliases file.

## Rules for changes
- `main` is protected: every change goes through a pull request, and all five `test (3.x)` jobs must pass. Don't push to `main` or force-push it.
- Keep the public API compatible: `Meteoalert`, `get_alert()`, `get_alerts()`, `suggest_areas()`, the alert keys, and the exceptions `WrongCountry`, `ServerError` and `UnexpectedError`. Home Assistant depends on them. The same goes for `AsyncMeteoalert` and its `async_` methods, and a change to one client goes in the other too.
- Semantic versioning in 0.x: new features bump the minor version, fixes the patch version. A breaking change needs a minor bump and a CHANGELOG entry saying so.
- Add a CHANGELOG entry under the unreleased version for any user-visible change, and update the README's "What changed from meteoalertapi" list if relevant.
- Every network call has a timeout (`TIMEOUT`, or `FEED_TIMEOUT` (60 s) for reading a country's feed, since Germany's 13 MB JSON feed takes 20–30 s to start; with aiohttp, as `sock_connect`/`sock_read`, not a total, so the 33 MB geocodes file isn't cut off). Errors raise the library's exceptions, never print.
- Python 3.10+. The only required dependency is `requests` (`xmltodict` was dropped in 0.11.0); `aiohttp` is the optional `async` extra (`pip install "meteoalarmapi[async]"`) and is in the `test` extra.

## Releases
- Publishing a GitHub release `vX.Y.Z` runs `.github/workflows/release.yml`: tests, build, then upload to PyPI by trusted publishing (environment `pypi`). No tokens are stored.
- Before the release, set the version in `pyproject.toml` and the date in `CHANGELOG.md`, through a PR.
- With `gh release create --target`, give the full commit SHA: a short one is rejected. pip can take a minute or two to see a new version after the upload.
- `.github/workflows/testpypi.yml` (manual: Actions → testpypi → Run workflow) does a dry run to test.pypi.org. TestPyPI rejects a version it already has, so use a dev version such as `0.4.1.dev1` for repeat runs.
- Install from TestPyPI with `pip install -i https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ meteoalarmapi`.

## Plan
The roadmap is in the GitHub issues and the [project board](https://github.com/users/mastermc0/projects/1), and the released versions are in `CHANGELOG.md`. Home Assistant's `meteoalarm` integration is at Platinum from 2027.1, with UI setup, setup by location (#29), the country check and the `get_warnings` action (#39). Next there: the warning event entity (#14, on 0.14.0's `AlertTracker`), then the warning level sensor (#13, on `awareness_level()`). MeteoalarmCard shows every warning once its own PR lands (#15). Partial region names stop matching in Home Assistant 2027.7 (#25). Areas overlap on the map in several countries (Lithuania's counties and municipalities, Ireland's sea areas, Paris), which name matching can't cover and location matching does.

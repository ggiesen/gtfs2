"""Shared fixtures for the gtfs2 test suite.

Design notes worth knowing before writing a test here
-----------------------------------------------------

**Real pygtfs, synthetic feeds.** Every test builds a small GTFS zip and loads
it through ``pygtfs`` into a real SQLite database. ``gtfs_helper`` issues raw SQL
through SQLAlchemy, and several reported bugs live inside those SQL strings, so
mocking the database layer would hide exactly the class of defect this suite
exists to catch.

**The clock cannot be frozen.** ``get_next_departure`` mixes two notions of
"now": Python's, via ``dt_util.now()``, and SQLite's, via ``date('now')``.
``freezegun`` patches the former and has no effect on the latter, because SQLite
reads the system clock in C. A test that freezes time therefore puts the two
halves of the query into disagreement and fails for reasons unrelated to the
behaviour under test.

The workable approach, used throughout, is to build feeds whose service dates
are computed *relative to the real current date* with the ``today``/``tomorrow``
helpers below. Tests assert on relationships ("this trip is attributed to
tomorrow") rather than on absolute timestamps.

Note also that ``date('now')`` is UTC while ``dt_util.now()`` is local. For any
timezone east of UTC, and for several hours each day west of it, the two
disagree about what day it is. That is issue #166, and it means a test running
late in the evening can behave differently from the same test at noon. Tests
that care about this pin the timezone explicitly.
"""

from __future__ import annotations

import datetime
import itertools
import os
import logging
import re
from pathlib import Path

import pytest

from .fixtures.gtfs_feed import build_feed
from .fixtures.real_feeds import FEEDS, fetch_out_of_process


def pytest_addoption(parser):
    parser.addoption(
        "--real-feeds",
        action="store_true",
        default=False,
        help=(
            "Run tests against real GTFS feeds downloaded from transit agencies. "
            "Off by default: it needs network access, pulls tens of megabytes, and "
            "the data changes underneath you, so it has no place in a CI gate."
        ),
    )
    parser.addoption(
        "--no-known-failures",
        action="store_true",
        default=False,
        help=(
            "Ignore tests/known_failures.py and report the reproductions as "
            "plain failures instead of expected ones."
        ),
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_feed: exercises a real agency feed; requires --real-feeds and network",
    )


def pytest_collection_modifyitems(config, items):
    """Apply the real-feed gate and the known-failure registry.

    Both live in one hook because pytest takes a single definition per module:
    a second ``def pytest_collection_modifyitems`` further down would silently
    rebind the name and disable everything the first one did.

    The known-failure markers are **strict**, so a listed reproduction that
    starts passing fails the run rather than passing quietly. That is what makes
    a green result mean "nothing regressed *and* nothing was fixed without the
    registry being updated". See ``tests/known_failures.py``.
    """
    if not config.getoption("--no-known-failures"):
        from .known_failures import KNOWN_FAILURES

        for item in items:
            reason = KNOWN_FAILURES.get(item.nodeid)
            if reason is not None:
                item.add_marker(pytest.mark.xfail(reason=reason, strict=True))

    if config.getoption("--real-feeds"):
        return
    skip = pytest.mark.skip(reason="needs --real-feeds (network, large downloads)")
    for item in items:
        if "real_feed" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def real_feed_zip():
    """Return a callable that yields a cached real feed by key.

    Skips rather than fails when a feed cannot be fetched. These are third-party
    servers; their availability says nothing about whether gtfs2 is correct.

    The download runs out of process -- see ``fetch_out_of_process`` -- because
    pytest-homeassistant-custom-component blocks sockets and pins allowed hosts
    to 127.0.0.1 for the whole suite. That default is worth keeping, so this
    steps around it rather than switching it off.
    """

    def _get(key: str) -> Path:
        feed = FEEDS[key]
        try:
            return fetch_out_of_process(feed)
        except Exception as err:  # noqa: BLE001 - any network failure means skip
            pytest.skip(f"could not fetch {feed.name}: {err}")

    return _get

# Home Assistant's custom-component test harness provides the ``hass`` fixture
# and the enable_custom_integrations plumbing.
pytest_plugins = ["pytest_homeassistant_custom_component"]

# pygtfs turns on SQLAlchemy statement logging when imported, which buries
# assertion failures under every INSERT it issues. Nothing here needs it.
logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
logging.getLogger("sqlalchemy").setLevel(logging.WARNING)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/gtfs2 during tests.

    Home Assistant refuses to load custom integrations in tests unless asked;
    without this every test fails at import rather than at its assertion.
    """
    yield


def _fmt(day: datetime.date) -> str:
    """GTFS calendar dates are YYYYMMDD strings with no separators."""
    return day.strftime("%Y%m%d")


def _ha_today(hass) -> datetime.date:
    """Today's date in Home Assistant's configured timezone.

    Deliberately not ``datetime.date.today()``. That returns the date in the
    *process* timezone, and ``scripts/run-tests.sh`` sets ``TZ=UTC`` so a pinned
    clock is unambiguous. The feeds and Home Assistant run on a real timezone, so
    the two disagree for part of every day -- which is the very confusion these
    tests exist to catch. Deriving from ``dt_util.now()`` keeps the fixtures
    consistent with the code under test.
    """
    import homeassistant.util.dt as dt_util

    return dt_util.now().date()


@pytest.fixture
def today(hass) -> str:
    """Today's date as GTFS writes it, in Home Assistant's timezone."""
    return _fmt(_ha_today(hass))


@pytest.fixture
def tomorrow(hass) -> str:
    return _fmt(_ha_today(hass) + datetime.timedelta(days=1))


@pytest.fixture
def yesterday(hass) -> str:
    return _fmt(_ha_today(hass) - datetime.timedelta(days=1))


@pytest.fixture
def weekday_column(hass) -> str:
    """Lowercase weekday name, which is how calendar.txt names its columns.

    ``get_next_departure`` interpolates this straight into SQL as
    ``calendar.{weekday}``, so a feed whose calendar row does not enable today's
    column produces no departures at all.
    """
    return _ha_today(hass).strftime("%A").lower()


#: Timezone used by both Home Assistant and the default synthetic feed.
#
# These must agree or every date comparison in the suite acquires an avoidable
# confound: the HA test harness defaults to US/Pacific while the feed builder
# declares America/Toronto, so a departure at 00:30 Toronto time converts to
# 21:30 the previous day in Pacific and looks like it was attributed to today.
# Real deployments have the two aligned; tests that specifically care about
# disagreement set it explicitly rather than inheriting an accident.
DEFAULT_TZ = "America/Toronto"


@pytest.fixture(autouse=True)
async def align_hass_timezone(hass):
    """Point Home Assistant at the same timezone the default feed declares."""
    await hass.config.async_set_time_zone(DEFAULT_TZ)
    yield


#: Candidate timezones spanning the extremes of the UTC offset range. One of
#: these is guaranteed to have a different calendar date from UTC at any given
#: moment: the far-eastern ones are ahead when UTC is late in the day, the
#: far-western ones behind when UTC is early.
_SKEWED_ZONES = (
    "Pacific/Kiritimati",  # UTC+14
    "Pacific/Auckland",  # UTC+12/13
    "Australia/Sydney",  # UTC+10/11
    "Asia/Tokyo",  # UTC+9
    "Pacific/Midway",  # UTC-11
    "Pacific/Honolulu",  # UTC-10
    "America/Anchorage",  # UTC-9/8
    "America/Los_Angeles",  # UTC-8/7
)


def _faketime_works() -> bool:
    """Detect whether the process is running under libfaketime.

    Checked by behaviour rather than by inspecting ``LD_PRELOAD``: the variable
    can be set without the library loading, and the library can be loaded through
    other means. Either way what matters is whether setting ``FAKETIME`` actually
    moves the clock.

    ``FAKETIME_NO_CACHE=1`` is what makes the value re-read on every call, which is
    what allows one pytest process to visit many instants.
    """
    import sqlite3

    probe = "@2001-02-03 04:05:06"
    previous = os.environ.get("FAKETIME")
    try:
        os.environ["FAKETIME"] = probe
        moved = datetime.datetime.now().year == 2001
        # SQLite reads the clock in C, so confirm it followed too. That is the
        # whole reason for using libfaketime instead of freezegun.
        with sqlite3.connect(":memory:") as connection:
            sqlite_year = connection.execute("select strftime('%Y','now')").fetchone()[0]
        return moved and sqlite_year == "2001"
    finally:
        if previous is None:
            os.environ.pop("FAKETIME", None)
        else:
            os.environ["FAKETIME"] = previous


@pytest.fixture(scope="session")
def faketime_available() -> bool:
    return _faketime_works()


@pytest.fixture
def fake_clock(faketime_available):
    """Pin the process clock, for Python *and* SQLite, to a given UTC instant.

    ``get_next_departure`` compares dates computed in Python against dates
    computed by SQLite. ``freezegun`` cannot help, because it patches Python's
    time functions and SQLite reads the system clock through libc. libfaketime
    intercepts at that level instead, so both agree.

    That removes the constraint the rest of this suite was written around, and with
    it a whole category of conditional skipping: DST boundaries, UTC rollover in
    both directions, and end-of-validity dates all become reachable at any hour of
    any day.

    Requires the suite to be launched under the preload, for example::

        LD_PRELOAD=/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1 \\
        FAKETIME_NO_CACHE=1 TZ=UTC pytest

    ``scripts/run-tests.sh`` does this. Without it, tests using this fixture skip
    rather than fail: the suite stays useful, and the dependency stays optional.

    The runner sets ``TZ=UTC`` so the instant passed here is unambiguously UTC.
    Home Assistant's own timezone is separate, set with
    ``hass.config.async_set_time_zone``, which is what makes "01:30 local on a
    spring-forward morning" expressible.
    """
    if not faketime_available:
        pytest.skip(
            "needs libfaketime; run via scripts/run-tests.sh, or "
            "apt install faketime"
        )

    applied: list[str] = []
    # Whatever the clock was before this test. Usually unset, but the whole
    # point of scripts/time-sweep.sh is to run the suite under an ambient
    # FAKETIME, and that value has to survive.
    previous = os.environ.get("FAKETIME")

    def _set(utc_instant: str) -> None:
        """``utc_instant`` is 'YYYY-MM-DD HH:MM:SS', interpreted as UTC."""
        os.environ["FAKETIME"] = "@" + utc_instant
        applied.append(utc_instant)

    yield _set

    # Restore, do not delete. Popping unconditionally destroyed an ambient
    # FAKETIME set by the caller, so the first test to pin the clock silently
    # returned the *rest of the session* to the real system clock. That made
    # results order-dependent, and made the time sweep report "identical at
    # every instant" for the worst possible reason: the instant was being
    # thrown away a few tests in, so nothing was actually varying.
    if previous is None:
        os.environ.pop("FAKETIME", None)
    else:
        os.environ["FAKETIME"] = previous


def _zone_skewed(direction: int) -> str | None:
    """Find a timezone currently ``direction`` days away from the UTC date.

    ``direction`` is +1 for a local date ahead of UTC, -1 for behind.
    """
    import zoneinfo

    utc_now = datetime.datetime.now(datetime.timezone.utc)
    for name in _SKEWED_ZONES:
        local = utc_now.astimezone(zoneinfo.ZoneInfo(name))
        if (local.date() - utc_now.date()).days == direction:
            return name
    return None


@pytest.fixture
def utc_skewed_timezone() -> str:
    """A timezone whose local date differs from the UTC date *right now*, either way.

    Several defects depend on code comparing a UTC date against a local one. Those
    only misbehave during the hours when the two disagree -- four hours a day in
    Toronto, thirteen in Auckland -- so a test written against a fixed timezone
    passes or fails according to what time the suite happens to run.

    Choosing the timezone at run time from the current UTC clock makes the
    disagreement unconditional, which turns a flaky reproduction into a
    deterministic one.
    """
    for direction in (1, -1):
        name = _zone_skewed(direction)
        if name:
            return name
    # Unreachable: the candidate list spans UTC+14 to UTC-11, so at every instant
    # at least one of them is on a different date from UTC.
    pytest.skip("no candidate timezone differs from UTC right now")


@pytest.fixture
def timezone_ahead_of_utc() -> str:
    """A timezone whose local date is already *tomorrow* relative to UTC.

    Available for roughly the second half of each UTC day. Tests needing this
    direction skip otherwise rather than silently passing, because the defects it
    exposes are genuinely direction-specific: being ahead of UTC makes today's
    service vanish, being behind makes validity windows expire early.
    """
    name = _zone_skewed(1)
    if not name:
        pytest.skip(
            "no candidate timezone is a day ahead of UTC at this hour; this "
            "reproduction needs local > UTC"
        )
    return name


@pytest.fixture
def timezone_behind_utc() -> str:
    """A timezone whose local date is still *yesterday* relative to UTC.

    The mirror of ``timezone_ahead_of_utc``, available for roughly the first half
    of each UTC day.
    """
    name = _zone_skewed(-1)
    if not name:
        pytest.skip(
            "no candidate timezone is a day behind UTC at this hour; this "
            "reproduction needs local < UTC"
        )
    return name


@pytest.fixture
def gtfs_dir(hass, request):
    """A datasource directory private to this test, removed afterwards.

    ``gtfs_helper`` resolves the datasource location with
    ``hass.config.path(gtfs_dir)``, so this has to be a plain name relative to the
    Home Assistant config directory rather than a ``tmp_path``.

    That config directory is **shared across the whole session** and lives inside
    the installed ``pytest_homeassistant_custom_component`` package. A single
    shared ``gtfs2`` directory there has three consequences worth avoiding:

    * ``pygtfs.append_feed`` appends, so any filename reuse means one test reads
      another's trips. Unique filenames alone leave that one sanitisation
      collision away from returning.
    * Nothing cleans it, so feeds accumulate across runs indefinitely.
    * The files are written into site-packages, where they outlive the test
      session and would be silently discarded by a reinstall.

    A directory per test removes all three: isolation no longer depends on naming,
    and teardown bounds the disk use.
    """
    import shutil

    safe = re.sub(r"[^A-Za-z0-9_]+", "_", request.node.name)[:80]
    name = f"gtfs2_{safe}"
    directory = Path(hass.config.path(name))
    if directory.exists():  # residue from an interrupted earlier run
        shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True, exist_ok=True)

    yield name

    # make_schedule depends on this fixture, so its teardown (which disposes the
    # SQLAlchemy engines) has already run by the time we get here and no handles
    # remain open on the sqlite files.
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def make_schedule(hass, gtfs_dir, request):
    """Build a feed, load it with pygtfs, and return (schedule, file_stem).

    The file stem is what ``_data["file"]`` expects: gtfs_helper derives
    ``<stem>.sqlite`` and ``<stem>.zip`` from it.

    Isolation matters more here than it looks. ``hass.config.path()`` is not
    per-test, and ``pygtfs.append_feed`` *appends* rather than replaces, so a
    fixed filename silently accumulates every feed the session has built. Tests
    then read other tests' trips and report failures that have nothing to do
    with the code under test. Each call therefore gets a unique stem, and any
    pre-existing database of that name is removed first.
    """
    import pygtfs

    created: list = []
    counter = itertools.count()

    def _make(name: str | None = None, **feed_kwargs):
        # Node name keeps the file identifiable when a test leaves one behind;
        # the counter keeps a single test calling this twice from colliding.
        stem = name or "%s_%d" % (
            re.sub(r"[^A-Za-z0-9_]+", "_", request.node.name)[:60],
            next(counter),
        )
        directory = Path(hass.config.path(gtfs_dir))
        directory.mkdir(parents=True, exist_ok=True)
        zip_path = directory / f"{stem}.zip"
        db_path = directory / f"{stem}.sqlite"
        for stale in (zip_path, db_path):
            if stale.exists():
                stale.unlink()

        build_feed(zip_path, **feed_kwargs)
        schedule = pygtfs.Schedule(str(db_path))
        pygtfs.append_feed(schedule, str(zip_path))

        # Guard against the failure mode above rather than trusting the naming:
        # a freshly built feed must contain exactly the trips we asked for.
        expected = len(feed_kwargs.get("trips", []) or [])
        if "trips" in feed_kwargs and feed_kwargs["trips"] is not None:
            actual = len(schedule.trips)
            assert actual == expected, (
                f"feed isolation broken: built {expected} trips, database has "
                f"{actual}. A stale .sqlite is being appended to."
            )

        created.append(schedule)
        return schedule, stem

    yield _make

    for schedule in created:
        try:
            schedule.engine.dispose()
        except Exception:  # pragma: no cover - cleanup only
            pass


@pytest.fixture
def make_data(gtfs_dir):
    """Build the ``_data`` dict that ``get_next_departure`` consumes.

    Defaults describe the train case (``route_type`` "2"), because that path
    matches stops by *name* with a LIKE, which is what the Metrolinx-style feeds
    this integration is most used with require. Note route_type is a string, not
    an int; the helper compares it to the literal "2".
    """

    def _make(schedule, file: str, **overrides):
        data = {
            "schedule": schedule,
            "route_type": "2",
            "origin": "Origin",
            "destination": "Destination",
            "offset": 0,
            "include_tomorrow": False,
            "gtfs_dir": gtfs_dir,
            "file": file,
        }
        data.update(overrides)
        return data

    return _make

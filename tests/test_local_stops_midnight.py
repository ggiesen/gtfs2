"""Local stops: departures whose clock time belongs to the next day.

Why this file exists
-------------------

In issue #166 the maintainer described the cost of verifying this area by hand:

    "I am currently working on a bug that misprinted departure times for
    local_stops ... someone else does a bit of testing which is a PITA (above
    bug required me to simulate vancouver)"

and in #163, against the TransLink Vancouver feed, the case itself:

    "in certain cases this can be 2026-07-26T24:05:00 ... i.e. it is still on
    'today' date but tomorrow time"

Commit 4c10cc3 ("Bugfixes in local stops") lists among its fixes "incorrect
display of trips today with a departure time 'today' but which are actually
'tomorrow'".

That is a GTFS clock time past 24:00. The trip belongs to *today's service day*,
so the feed lists it under today, but its wall-clock moment is tomorrow morning.
A local-stop element must therefore report tomorrow's date and a 00:xx time, not
today's date and 24:xx.

Reproducing that by hand means pointing a Home Assistant instance at the
TransLink feed, moving the configured timezone to America/Vancouver, arranging a
device_tracker near a stop that happens to have a post-midnight departure, and
waiting for the right moment. This file does it in under a second, for several
cities at once, with no network and no configuration changes.

These tests pass on main. That is the point: they pin the fix so it cannot
regress silently, and they demonstrate that this class of bug is cheap to check
once the harness exists.
"""

from __future__ import annotations

import datetime
import zoneinfo

import pytest

from custom_components.gtfs2.gtfs_helper import get_local_stops_next_departures

from .fixtures.gtfs_feed import CalendarEntry, Stop, Trip

#: Cities chosen for their UTC offsets rather than sentiment. Vancouver is the one
#: the maintainer simulated by hand; the others straddle UTC so a date computed in
#: the wrong zone lands on a different day in each.
CITIES = {
    "America/Vancouver": (49.2827, -123.1207),  # TransLink, UTC-7
    "Europe/Paris": (48.8566, 2.3522),  # SNCF, the maintainer's own feed, UTC+2
    "Australia/Sydney": (-33.8688, 151.2093),  # UTC+10
}


class _LocalStopCoordinatorStub:
    """The minimum surface ``get_local_stops_next_departures`` reads off ``self``.

    The real coordinator is a ``DataUpdateCoordinator`` bound to a config entry,
    which is a lot of machinery to stand up for a query that only needs a data
    dict, a hass reference and the realtime switch. Attributes the function
    *assigns* (``_route``, ``_trip_id`` and friends) need no initial value.
    """

    def __init__(self, hass, data):
        self.hass = hass
        self._data = data
        # Realtime off: this file is about static schedule attribution. The RT
        # path is exercised separately and needs protobuf fixtures.
        self._realtime = False
        self._rt_data = {}
        self._rt_group = None
        self._headers = None
        self._trip_update_url = None
        self._icon = "mdi:bus"


@pytest.fixture
def local_stop_setup(hass, make_schedule, gtfs_dir):
    """Build a feed plus a device_tracker beside its stop, and return a caller.

    Local stops are selected by proximity to a tracked device, so a test cannot
    exercise the query without an entity carrying coordinates. Placing the tracker
    exactly on the stop keeps the geo filter out of the way of what is under test.
    """

    def _setup(timezone: str, departure: str, *, include_tomorrow: bool = True):
        latitude, longitude = CITIES[timezone]
        tracker = "device_tracker.test_phone"
        hass.states.async_set(
            tracker,
            "not_home",
            {"latitude": latitude, "longitude": longitude, "source_type": "gps"},
        )

        every_day = CalendarEntry(
            service_id="S1",
            monday=1,
            tuesday=1,
            wednesday=1,
            thursday=1,
            friday=1,
            saturday=1,
            sunday=1,
        )
        schedule, name = make_schedule(
            agency_timezone=timezone,
            stops=[
                Stop("STOP_A", "Origin", latitude, longitude),
                # Deliberately far away. With both stops on the tracker both are
                # "local", and the destination's own later time is then easy to
                # mistake for the origin's being wrong.
                Stop("STOP_B", "Destination", latitude + 1.0, longitude + 1.0),
            ],
            calendar=[every_day],
            trips=[
                Trip(
                    trip_id="POST_MIDNIGHT",
                    service_id="S1",
                    stop_times=[
                        ("STOP_A", departure, departure),
                        # One hour later, preserving the past-midnight offset.
                        (
                            "STOP_B",
                            "%02d:%s" % (int(departure[:2]) + 1, departure[3:]),
                            "%02d:%s" % (int(departure[:2]) + 1, departure[3:]),
                        ),
                    ],
                )
            ],
        )

        data = {
            "schedule": schedule,
            "file": name,
            "gtfs_dir": gtfs_dir,
            "offset": 0,
            "include_tomorrow": include_tomorrow,
            "device_tracker_id": tracker,
            # Wide enough that "is it within the next N minutes" never decides the
            # outcome; this file is about which *date* a departure is filed under.
            "timerange": 24 * 60,
            "timerange_history": 0,
            "radius": 500,
        }
        return _LocalStopCoordinatorStub(hass, data)

    return _setup


@pytest.mark.parametrize("timezone", list(CITIES))
async def test_post_midnight_departure_is_filed_under_tomorrow(
    hass, local_stop_setup, fake_clock, timezone
):
    """A 24:05 departure belongs to tomorrow, and reads as 00:05.

    This is the exact case from #163 that required simulating Vancouver, now run
    for three cities on three continents in a single test.

    GTFS times past 24:00 continue today's service day into the following
    morning. The element must therefore carry tomorrow's date and a normalised
    00:05 clock time. Reporting "24:05" or today's date is what #163 and the third
    item in 4c10cc3 describe.

    The clock is pinned because this ran on the ambient one and was therefore
    date-dependent: Sydney is UTC+10, so at 14:00 UTC it has already crossed
    midnight, "tomorrow" computed here and the date the coordinator files under
    refer to different days, and the Sydney case fails. It passed on the day it
    was written and failed on most others. 10:00 UTC puts Vancouver at 03:00,
    Paris at 12:00 and Sydney at 20:00 -- all three comfortably inside the same
    local day.
    """
    fake_clock("2026-06-10 10:00:00")
    await hass.config.async_set_time_zone(timezone)
    coordinator = local_stop_setup(timezone, "24:05:00")

    result = get_local_stops_next_departures(coordinator)
    assert result, f"no local stops returned for {timezone}"

    departures = [
        element
        for stop in result
        for element in stop.get("departure", [])
        if element.get("trip_id") == "POST_MIDNIGHT"
        and element.get("stop_id") == "STOP_A"
    ]
    assert departures, (
        f"the 24:05 trip was not returned at all for {timezone}; it should appear "
        "as an early-morning departure"
    )

    zone = zoneinfo.ZoneInfo(timezone)
    local_today = datetime.datetime.now(zone).date()
    tomorrow = (local_today + datetime.timedelta(days=1)).isoformat()

    for element in departures:
        assert element["departure"] == "00:05", (
            f"a 24:05 GTFS time should normalise to 00:05, got "
            f"{element['departure']!r} in {timezone}"
        )
        assert element["date"] == tomorrow, (
            f"a 24:05 departure is tomorrow morning, but it is filed under "
            f"{element['date']!r} rather than {tomorrow} in {timezone}. This is "
            "the misprint described in #163 and fixed in 4c10cc3."
        )


@pytest.mark.parametrize("timezone", list(CITIES))
async def test_ordinary_daytime_departure_stays_on_today(
    hass, local_stop_setup, fake_clock, timezone
):
    """The control: a plain mid-evening departure is still today's.

    Without this, a fix that labelled *everything* tomorrow would satisfy the test
    above. Pins the other direction.

    The clock is pinned rather than read, so the test does not depend on what hour
    the suite runs at. Reading the real clock made this fail whenever the chosen
    city happened to be just past midnight -- a genuine flake, and the reason
    libfaketime is worth the dependency.
    """
    # 10:00 UTC puts all three cities in the same local day with room before
    # midnight: Vancouver 03:00, Paris 12:00, Sydney 20:00. Chosen deliberately --
    # 12:00 UTC lands Sydney on 22:00 and the test skips.
    fake_clock("2026-06-10 10:00:00")
    await hass.config.async_set_time_zone(timezone)
    zone = zoneinfo.ZoneInfo(timezone)
    now = datetime.datetime.now(datetime.timezone.utc).astimezone(zone)
    if now.hour >= 22:
        pytest.skip("pinned instant leaves no headroom before local midnight")

    departure = (now + datetime.timedelta(minutes=45)).strftime("%H:%M:00")
    coordinator = local_stop_setup(timezone, departure)

    result = get_local_stops_next_departures(coordinator)
    assert result, f"no local stops returned for {timezone}"

    departures = [
        element
        for stop in result
        for element in stop.get("departure", [])
        if element.get("trip_id") == "POST_MIDNIGHT"
        and element.get("stop_id") == "STOP_A"
    ]
    assert departures, f"the {departure} trip was not returned for {timezone}"

    today = now.date().isoformat()
    for element in departures:
        assert element["date"] == today, (
            f"a departure {departure} later today was filed under "
            f"{element['date']!r} instead of {today} in {timezone}"
        )

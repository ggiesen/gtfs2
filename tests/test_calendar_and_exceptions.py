"""Service-day attribution: calendar.txt, calendar_dates.txt, and their interaction.

GTFS lets an agency describe service in two ways, and both are in wide use:

* ``calendar.txt`` -- a weekly pattern with a validity window.
* ``calendar_dates.txt`` -- explicit dates, either adding service
  (``exception_type`` 1) or removing it (``exception_type`` 2).

A feed may ship either, or both. Feeds carrying *only* ``calendar_dates.txt`` are
legal and common among European agencies, and they take a separate branch through
``get_next_departure``. That branch is where issue #164 lives.

Tests marked FAILS ON MAIN describe what a user expects rather than what the
code currently does. They are reproductions, not regressions.
"""

from __future__ import annotations

import datetime

import pytest

from custom_components.gtfs2.gtfs_helper import get_next_departure

from .fixtures.gtfs_feed import CalendarEntry, Trip

#: 06:00 in America/Toronto, well inside the builder's default validity window.
#:
#: Early morning rather than midday on purpose: the issue #164 shapes below need
#: "now" to precede the trip's clock time, or today's row is filtered out as past
#: and the bug hides. Everything else in this file uses late-evening trips, which
#: are unaffected.
PINNED_INSTANT = "2026-08-02 10:00:00"


@pytest.fixture(autouse=True)
def _pin_the_clock(fake_clock):
    """Run every test in this file at a fixed instant.

    These tests compare dates the test computes in Python against dates the
    integration computes in SQLite. Python sees Home Assistant's timezone;
    SQLite's ``date('now')`` is UTC. For most of the day those agree and the
    tests pass. Once local time crosses into the window where UTC has already
    rolled over to tomorrow -- after 20:00 in Toronto -- they disagree, and four
    of the five tests here fail with no code change.

    That is the #166 skew showing up in the harness rather than in a
    reproduction, and it is the worst kind of failure to leave in a suite: it
    depends on what time the run started, so it looks like flakiness and trains
    people to re-run rather than read. ``test_timezone.py`` is where that skew is
    deliberately exercised.

    Pinning the clock costs a dependency on libfaketime -- without it these skip
    rather than run at a random hour -- and buys a result that does not depend on
    when CI happens to fire.
    """
    fake_clock(PINNED_INSTANT)


def _all_week(service_id: str = "S1") -> CalendarEntry:
    """A service that runs every day, so the weekday the suite runs on cannot
    change the outcome."""
    return CalendarEntry(
        service_id=service_id,
        monday=1,
        tuesday=1,
        wednesday=1,
        thursday=1,
        friday=1,
        saturday=1,
        sunday=1,
    )


def _trip(trip_id: str, service_id: str, depart: str) -> Trip:
    hour, minute, _ = depart.split(":")
    arrive = "%02d:%s:00" % ((int(hour) + 1) % 30, minute)
    return Trip(
        trip_id=trip_id,
        service_id=service_id,
        stop_times=[("STOP_A", depart, depart), ("STOP_B", arrive, arrive)],
    )


async def test_calendar_dates_only_feed_produces_a_departure(
    hass, make_schedule, make_data, today
):
    """A feed with no calendar.txt still yields today's departures.

    Pins existing behaviour. Establishes that the calendar_dates-only branch
    works at all, so the attribution test below is testing attribution rather
    than a feed that was never being read.
    """
    schedule, name = make_schedule(
        calendar=None,
        calendar_dates=[("S1", today, 1)],
        trips=[_trip("TODAY", "S1", "23:50:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name))

    assert result, "calendar_dates-only feed produced no departure at all"
    assert result["trip_id"] == "TODAY"
    assert result["day"] == "today"


def _local_date(stamp: str, hass) -> datetime.date:
    """Local calendar date of an ISO timestamp returned by the integration.

    The integration returns UTC timestamps. Comparing their ``.date()`` directly
    against a local date is wrong for most of the day in most timezones -- in
    Toronto, anything after 20:00 local already carries tomorrow's UTC date. An
    earlier version of these tests made exactly that mistake and passed for the
    wrong reason.
    """
    import homeassistant.util.dt as dt_util

    return datetime.datetime.fromisoformat(stamp).astimezone(
        dt_util.get_time_zone(hass.config.time_zone)
    ).date()


async def test_calendar_dates_only_feed_places_todays_and_tomorrows_trips_correctly(
    hass, make_schedule, make_data, today, tomorrow
):
    """Two calendar_dates services, one per day, land on the right local dates.

    Pins existing behaviour, compared in *local* time. Worth keeping even though
    it passes: it is the control for the next test, showing that the
    calendar_dates branch places trips correctly when each service names its own
    date.
    """
    schedule, name = make_schedule(
        calendar=None,
        calendar_dates=[("S_TODAY", today, 1), ("S_TOMORROW", tomorrow, 1)],
        trips=[
            _trip("TODAY", "S_TODAY", "23:55:00"),
            _trip("TOMORROW", "S_TOMORROW", "00:30:00"),
        ],
    )
    data = make_data(schedule, name, include_tomorrow=True)
    result = get_next_departure(hass, data)

    assert result, "expected departures from a calendar_dates-only feed"
    trip_ids = result.get("next_departures_trip_id") or []
    departures = result.get("next_departures") or []
    placed = {
        trip_ids[i]: _local_date(stamp, hass) for i, stamp in enumerate(departures)
    }

    import homeassistant.util.dt as dt_util

    ha_today = dt_util.now().date()
    assert placed.get("TODAY") == ha_today
    assert placed.get("TOMORROW") == ha_today + datetime.timedelta(days=1)


async def test_calendar_dates_only_feed_labels_a_next_day_departure_as_tomorrow(
    hass, make_schedule, make_data, tomorrow
):
    """FAILS ON MAIN -- issue #164, the "no service today" shape.

    A calendar_dates-only feed where the *only* service runs tomorrow. This is
    the UP Express suspension shape: Metrolinx correctly published zero trips
    for 2026-07-25 and 2026-07-26, and the sensor still advertised a full
    timetable on those days.

    Two things are wrong on main. The ``day`` attribute says ``today`` for a
    departure that is genuinely tomorrow's, and -- worse -- ``next_departures``
    contains an entry dated *today*, a day the feed defines no service for at
    all.

    The attribution logic decides a trip belongs to the next service day partly
    by testing ``origin_depart_date != '1970-01-01'``, the epoch marker pinned in
    ``test_feed_builder``. That marker only distinguishes trips whose *clock
    time* rolls past 24:00; it carries no information about a trip on a later
    calendar date. calendar.txt feeds have a separate ``tomorrow`` column for
    this; the calendar_dates-only branch has no equivalent.

    **The clock is pinned deliberately.** Reproducing needs "now" to be earlier
    than the trip's clock time, so that today's slot is still a candidate. Run
    after 08:00 local and today's row is filtered out as past, only tomorrow's
    survives, and everything looks correct. An earlier version of this test did
    not pin the clock and therefore passed all afternoon -- which is very likely
    why this could not be reproduced on request.
    """
    schedule, name = make_schedule(
        calendar=None,
        calendar_dates=[("S_TOMORROW", tomorrow, 1)],
        trips=[_trip("TOMORROW", "S_TOMORROW", "08:00:00")],
    )
    data = make_data(schedule, name, include_tomorrow=True)
    result = get_next_departure(hass, data)

    assert result, (
        "a calendar_dates-only feed whose service runs tomorrow produced no "
        "departure at all with include_tomorrow set"
    )
    assert result["trip_id"] == "TOMORROW"

    # The sharper symptom: a departure dated today, on a day with no service.
    import homeassistant.util.dt as dt_util

    ha_today = dt_util.now().date()
    dated_today = [
        stamp for stamp in (result.get("next_departures") or [])
        if _local_date(stamp, hass) == ha_today
    ]
    assert not dated_today, (
        f"the feed defines service only for {tomorrow}, but these departures "
        f"are dated today ({ha_today}): {dated_today}. This is what makes a "
        "suspended service day still show a full timetable (issue #164)."
    )
    assert result["day"] == "tomorrow", (
        f"the only service runs tomorrow, but the departure is labelled "
        f"{result['day']!r} (issue #164). Consumers cannot tell a departure a "
        "day away from an imminent one."
    )


async def test_calendar_dates_only_feed_does_not_overwrite_todays_trip_id(
    hass, make_schedule, make_data, today, tomorrow
):
    """FAILS ON MAIN -- issue #164, the "same clock time" shape.

    Today and tomorrow each run a trip at 08:00 with different trip_ids, which
    is the ordinary case for a feed that redefines service per day. Today's
    08:00 departure must carry today's trip_id.

    On main both rows come back as ``TOMORROW_0800``. The calendar_dates half of
    the UNION orders by ``calendar_date``, so tomorrow's row overwrites today's
    at the same departure time -- the two are indistinguishable because
    ``origin_depart_date`` is the degenerate 1970-01-01 for both.

    This is the more common shape than the suspension case, and the more
    deceptive: the *times* are right, so a dashboard looks correct while the
    trip_id, headsign and route it names belong to the wrong service day. It is
    invisible whenever consecutive days share a timetable, which is most days.

    Same clock caveat as above: "now" must precede 08:00 or today's row is
    filtered out as past and there is nothing left to overwrite.
    """
    schedule, name = make_schedule(
        calendar=None,
        calendar_dates=[("S_TODAY", today, 1), ("S_TOMORROW", tomorrow, 1)],
        trips=[
            _trip("TODAY_0800", "S_TODAY", "08:00:00"),
            _trip("TOMORROW_0800", "S_TOMORROW", "08:00:00"),
        ],
    )
    result = get_next_departure(hass, make_data(schedule, name, include_tomorrow=True))

    assert result, "expected a departure from a calendar_dates-only feed"
    assert result["trip_id"] == "TODAY_0800", (
        f"the next departure is today's 08:00, but it is labelled with "
        f"{result['trip_id']!r} -- tomorrow's trip. Tomorrow's row overwrites "
        "today's at the same clock time (issue #164)."
    )
    trip_ids = result.get("next_departures_trip_id") or []
    assert trip_ids[:2] != ["TOMORROW_0800", "TOMORROW_0800"], (
        f"both listed departures carry the same trip_id {trip_ids[:2]}, so "
        "today's service day is reported with tomorrow's trip"
    )


async def test_calendar_dates_removal_suppresses_tomorrows_departure(
    hass, make_schedule, make_data, tomorrow
):
    """FAILS ON MAIN -- unquoted date literal in the tomorrow subquery.

    A service runs every day per calendar.txt, but calendar_dates.txt removes it
    tomorrow with ``exception_type`` 2. With ``include_tomorrow`` set, tomorrow
    must not be offered.

    On main it is, because the subquery interpolates the date without quoting::

        ... where service_id=trip.service_id and date = 2026-07-28 ...

    SQLite parses that bare token as arithmetic, not as a date: 2026 minus 7
    minus 28 evaluates to 1991. The comparison is therefore between the stored
    date string and the integer 1991, which never matches, so the removal is
    silently ignored and cancelled service keeps being advertised.

    Quoting the value is the whole fix. The same pattern appears wherever a date
    is interpolated rather than bound.
    """
    schedule, name = make_schedule(
        calendar=[_all_week("S1")],
        calendar_dates=[("S1", tomorrow, 2)],  # 2 = service removed
        trips=[_trip("DAILY", "S1", "00:30:00")],
    )
    data = make_data(schedule, name, include_tomorrow=True)
    result = get_next_departure(hass, data)

    trip_ids = result.get("next_departures_trip_id") or []
    departures = result.get("next_departures") or []
    import homeassistant.util.dt as dt_util

    tomorrow_date = dt_util.now().date() + datetime.timedelta(days=1)

    offered_tomorrow = [
        trip_ids[i]
        for i, stamp in enumerate(departures)
        if datetime.datetime.fromisoformat(stamp).date() == tomorrow_date
    ]

    assert not offered_tomorrow, (
        f"service was removed for {tomorrow_date} by a calendar_dates exception "
        f"but these departures were still offered: {offered_tomorrow}. The date "
        "literal in the tomorrow subquery is unquoted, so SQLite compares "
        "against integer arithmetic and the exception never matches."
    )


async def test_calendar_dates_addition_creates_service_on_a_dark_day(
    hass, make_schedule, make_data, today
):
    """calendar_dates can add service on a day the weekly pattern excludes.

    Pins existing behaviour, and guards the opposite direction from the removal
    test above: exception_type 1 must be honoured even when calendar.txt says the
    service does not run today. Agencies use this for holiday timetables.
    """
    import homeassistant.util.dt as dt_util
    weekday = dt_util.now().strftime("%A").lower()
    dark = {
        day: 0
        for day in (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
        )
    }
    schedule, name = make_schedule(
        calendar=[CalendarEntry(service_id="S1", **dark)],
        calendar_dates=[("S1", today, 1)],  # 1 = service added
        trips=[_trip("EXTRA", "S1", "23:50:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name))

    assert result, (
        f"calendar.txt has {weekday}=0 but calendar_dates adds service today; "
        "the departure should still be offered"
    )
    assert result["trip_id"] == "EXTRA"

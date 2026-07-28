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

#: Midday in the feed's timezone, well inside the builder's default validity
#: window. The exact instant does not matter; that it is *fixed* does.
PINNED_INSTANT = "2026-07-27 16:00:00"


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
    """FAILS ON MAIN -- issue #164.

    A calendar_dates-only feed where the *only* service runs tomorrow. The next
    departure is therefore genuinely tomorrow's, and the ``day`` attribute must
    say so: automations and dashboards use it to decide whether a departure is
    imminent or a day away.

    On main the departure is returned but labelled ``today``. The attribution
    logic decides a trip belongs to the next service day partly by testing
    ``origin_depart_date != '1970-01-01'`` -- the epoch marker pinned in
    ``test_feed_builder``. That marker only distinguishes trips whose *clock
    time* rolls past 24:00; it carries no information about a trip on a later
    calendar date. calendar.txt feeds have a separate ``tomorrow`` column to
    cover this, but the calendar_dates-only branch has no equivalent.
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
    assert result["day"] == "tomorrow", (
        f"the only service runs tomorrow, but the departure is labelled "
        f"{result['day']!r} (issue #164). Consumers cannot tell a departure a "
        "day away from an imminent one."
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

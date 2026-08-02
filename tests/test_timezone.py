"""UTC versus local date handling -- issues #166 and #164.

``get_next_departure`` computes "now" twice from different clocks:

* Python, via ``dt_util.now()``, which is **local** to the Home Assistant
  timezone. Used to build ``now_date``, ``tomorrow_date`` and the returned
  timestamps.
* SQLite, via ``date('now')``, which is **UTC** and cannot be influenced from
  Python. Used inside the query to select service days and to decide whether a
  calendar_dates row belongs to tomorrow.

Whenever the two clocks disagree about the calendar date -- which is for part of
every day in every timezone that is not UTC -- the query selects service for one
day and labels it against another.

Why these tests pin the timezone at run time
--------------------------------------------

The window of disagreement is the agency's offset from UTC: roughly four hours a
day in Toronto, thirteen in Auckland, and none at all in London during winter. A
test written against a fixed timezone therefore passes or fails depending on when
it runs, which is worse than no test. The ``utc_skewed_timezone`` fixture picks a
zone whose local date differs from UTC *at this moment*, making the reproduction
unconditional.

This also means the defect is not exotic. Any user east of UTC sees it every
evening; any user west of it sees it every early morning.
"""

from __future__ import annotations

import datetime
import zoneinfo

import pytest

from custom_components.gtfs2.gtfs_helper import get_next_departure

from .fixtures.gtfs_feed import CalendarEntry, Trip


def _trip(trip_id: str, service_id: str, depart: str) -> Trip:
    hour, minute, _ = depart.split(":")
    arrive = "%02d:%s:00" % ((int(hour) + 1) % 30, minute)
    return Trip(
        trip_id=trip_id,
        service_id=service_id,
        stop_times=[("STOP_A", depart, depart), ("STOP_B", arrive, arrive)],
    )


def _utc_date_str() -> str:
    """Today's date as SQLite's ``date('now')`` sees it."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")


def _dates_in(zone_name: str) -> tuple[str, str]:
    """Return (today, tomorrow) as GTFS strings in the given timezone."""
    zone = zoneinfo.ZoneInfo(zone_name)
    local_today = datetime.datetime.now(zone).date()
    return (
        local_today.strftime("%Y%m%d"),
        (local_today + datetime.timedelta(days=1)).strftime("%Y%m%d"),
    )


async def test_service_today_is_found_when_utc_has_already_rolled_over(
    hass, make_schedule, make_data, utc_skewed_timezone
):
    """FAILS ON MAIN -- issue #166.

    A calendar_dates-only feed with service on *today's local date*, in a
    timezone where UTC currently reports a different date.

    The query selects calendar_dates rows with
    ``calendar_date_today.date = date('now')``, and ``date('now')`` is UTC. When
    UTC and local disagree, the row for today's local date is not selected and
    the user is told there is no service, on a day the timetable plainly runs.

    The fix is to bind the local date as a parameter rather than letting SQLite
    supply its own idea of today. Note the same function already does this
    correctly for local stops -- ``date(:now_offset)`` at line 992 -- so the
    pattern is established in the file; only this branch was missed.
    """
    await hass.config.async_set_time_zone(utc_skewed_timezone)
    local_today, _ = _dates_in(utc_skewed_timezone)

    schedule, name = make_schedule(
        agency_timezone=utc_skewed_timezone,
        calendar=None,
        calendar_dates=[("S1", local_today, 1)],
        trips=[_trip("TODAY", "S1", "23:55:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name))

    utc_date = datetime.datetime.now(datetime.timezone.utc).date()
    assert result, (
        f"service is scheduled for {local_today} (today in "
        f"{utc_skewed_timezone}) but no departure was returned. SQLite's "
        f"date('now') is {utc_date}, so the calendar_dates row for the local "
        "date is never selected (issue #166)."
    )
    assert result["trip_id"] == "TODAY"


async def test_daily_service_yields_a_future_departure_when_utc_has_rolled_over(
    hass, make_schedule, make_data, fake_clock
):
    """FAILS ON MAIN -- issues #164 and #166 share this root cause.

    A calendar_dates-only feed declaring service on three consecutive dates --
    the UTC date, today's local date and tomorrow's -- with a trip that has
    already departed today. With ``include_tomorrow`` set there is unambiguously
    a future departure available: tomorrow's instance of the same trip.

    On main nothing is returned at all.

    The calendar_dates branch decides both *which* service days to select and
    *whether* a row counts as tomorrow's using SQLite's ``date('now')``, which is
    UTC::

        AND (calendar_date_today.date = date('now')
             OR calendar_date_today.date = date('now','+1 day'))
        CASE WHEN date('now') < calendar_date_today.date THEN 1 ELSE 0 END

    while the departure times it is compared against are built from
    ``dt_util.now()``, which is local. Once the two clocks disagree about the
    date, the selected service days and the time window no longer describe the
    same day, and the result collapses.

    This is why #164 ("tomorrow's trips filed under today for feeds with only
    calendar_dates") reproduces for some users and not others, and appears to come
    and go for the same user: the window of disagreement is the agency's UTC
    offset -- an evening problem east of UTC, an early-morning one west of it,
    and absent entirely in UTC itself.

    Scope note: this asserts only that *some* future departure is offered, not
    how it is labelled. Attribution cannot be tested separately while the date
    basis is wrong, because nothing is selected to attribute. Once #166 is fixed
    this test should be tightened to check the ``day`` field.
    """
    # Both the instant and the zone are pinned rather than discovered. This test
    # needs two things at once: UTC and local must disagree about the date, and
    # enough of the local day must have elapsed to place a departure two hours in
    # the past without wrapping to yesterday.
    #
    # Taking whichever zone happened to be skewed *right now* satisfied the first
    # and not always the second, so the test skipped itself at some hours -- which
    # meant a #166 reproduction silently stopped reproducing depending on when CI
    # ran. Kiritimati at UTC+14 is 06:00 on the 3rd when UTC is 16:00 on the 2nd:
    # the dates differ, and six hours of local day have passed.
    fake_clock("2026-08-02 16:00:00")
    utc_skewed_timezone = "Pacific/Kiritimati"
    await hass.config.async_set_time_zone(utc_skewed_timezone)
    local_today, local_tomorrow = _dates_in(utc_skewed_timezone)

    zone = zoneinfo.ZoneInfo(utc_skewed_timezone)
    local_now = datetime.datetime.now(zone)
    assert local_now.hour >= 3, (
        f"pinned instant leaves only {local_now.hour}h of local day in "
        f"{utc_skewed_timezone}; a departure two hours back would wrap to yesterday"
    )
    departed = (local_now - datetime.timedelta(hours=2)).strftime("%H:%M:00")

    schedule, name = make_schedule(
        agency_timezone=utc_skewed_timezone,
        calendar=None,
        calendar_dates=[
            ("S1", _utc_date_str(), 1),
            ("S1", local_today, 1),
            ("S1", local_tomorrow, 1),
        ],
        trips=[_trip("RECURRING", "S1", departed)],
    )
    data = make_data(schedule, name, include_tomorrow=True)
    result = get_next_departure(hass, data)

    utc_date = datetime.datetime.now(datetime.timezone.utc).date()
    assert result, (
        f"service is declared on the UTC date ({utc_date}), today "
        f"({local_today}) and tomorrow ({local_tomorrow}) in "
        f"{utc_skewed_timezone}, and the {departed} trip has already gone, so "
        "tomorrow's instance should be offered. Nothing was returned: the "
        "UTC-based service-day selection and the local-time window disagree "
        "(issues #166/#164)."
    )

    zone = zoneinfo.ZoneInfo(utc_skewed_timezone)
    local_now = datetime.datetime.now(zone)
    departures = result.get("next_departures") or []
    assert departures, "no next_departures returned"

    # Every returned departure must be in the future in local terms. A departure
    # mis-attributed to today lands in the past, which is the user-visible
    # symptom: a sensor advertising a service that has already gone.
    stale = [
        stamp
        for stamp in departures
        if datetime.datetime.fromisoformat(stamp).astimezone(zone) < local_now
    ]
    assert not stale, (
        f"these departures are already in the past in {utc_skewed_timezone} "
        f"(local now {local_now.isoformat(timespec='minutes')}): {stale}. A "
        "next-day departure has been attributed to today (issue #164)."
    )


async def test_calendar_feed_start_and_end_dates_use_the_local_date(
    hass, make_schedule, make_data, fake_clock
):
    """FAILS ON MAIN -- the validity-window comparison is also UTC.

    A calendar.txt service whose validity window ends *today* in local terms.
    The query filters with ``calendar.end_date >= date('now')``, in UTC, so in a
    timezone behind UTC the window looks expired a day early and service
    disappears while the timetable still lists it.

    Feeds with short validity windows make this visible: the Metrolinx GO feed is
    valid for roughly six weeks, so its final day is reached often.

    The condition is *created* here rather than waited for. An earlier version of
    this test took whichever timezone happened to be behind UTC at the moment of
    the run, and so skipped for roughly half of each UTC day -- meaning whether
    the bug got reported depended on when CI fired. Pinning the clock inside the
    skew window makes it fire every time.
    """
    # 02:00 UTC on the 28th is 22:00 on the 27th in Toronto: UTC has rolled over,
    # local has not. That is the whole condition under test.
    fake_clock("2026-07-28 02:00:00")
    timezone_behind_utc = "America/Toronto"
    await hass.config.async_set_time_zone(timezone_behind_utc)
    local_today, _ = _dates_in(timezone_behind_utc)

    every_day = CalendarEntry(
        service_id="S1",
        monday=1,
        tuesday=1,
        wednesday=1,
        thursday=1,
        friday=1,
        saturday=1,
        sunday=1,
        start_date="20260101",
        end_date=local_today,  # last valid day is today, locally
    )
    schedule, name = make_schedule(
        agency_timezone=timezone_behind_utc,
        calendar=[every_day],
        trips=[_trip("LASTDAY", "S1", "23:55:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name))

    utc_date = datetime.datetime.now(datetime.timezone.utc).date()
    assert result, (
        f"the service is valid through {local_today} (today in "
        f"{timezone_behind_utc}) but returned nothing. The window is compared "
        f"against SQLite's date('now') = {utc_date}, so it appears to have "
        "expired a day early."
    )
    assert result["trip_id"] == "LASTDAY"

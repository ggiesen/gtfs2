"""Behaviour of ``get_next_departure``, the core scheduling query.

This is where most of the integration's logic lives and where three of the four
open bug reports we care about are rooted. The tests here build a feed, run the
real query against real SQLite, and assert on the returned dict.

Reading the results
-------------------

Several tests in this suite **fail against upstream main on purpose**. They
describe the behaviour a user expects, not the behaviour the code currently has,
and each names the issue it demonstrates. That is deliberate: a failing test is a
reproduction that a maintainer can run, which is worth more than a paragraph
claiming a bug exists.

Tests that merely pin down existing correct behaviour are marked as such in their
docstrings, so a future change that breaks them is clearly a regression rather
than a disagreement about intent.
"""

from __future__ import annotations

import datetime

import pytest

from custom_components.gtfs2.gtfs_helper import get_next_departure

from .fixtures.gtfs_feed import CalendarEntry, Trip


def _service_running_today() -> CalendarEntry:
    """A calendar entry whose only enabled day is today.

    ``get_next_departure`` interpolates today's weekday name straight into the
    SQL (``calendar.{weekday}``), so a feed that does not enable the current day
    yields nothing at all. Building the calendar around the real current day
    keeps that from silently emptying the result on, say, a Saturday.
    """
    import homeassistant.util.dt as dt_util
    weekday = dt_util.now().strftime("%A").lower()
    kwargs = {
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
    kwargs[weekday] = 1
    return CalendarEntry(service_id="S1", **kwargs)


def _trip_at(trip_id: str, depart: str, arrive: str, service_id: str = "S1") -> Trip:
    return Trip(
        trip_id=trip_id,
        service_id=service_id,
        stop_times=[("STOP_A", depart, depart), ("STOP_B", arrive, arrive)],
    )


async def test_returns_a_departure_for_a_service_running_today(
    hass, make_schedule, make_data
):
    """Baseline: a trip later today is found and described.

    Pins existing correct behaviour. If this breaks, the query itself is broken
    and every other test here becomes uninterpretable.
    """
    # 23:50 is late enough that it is still ahead of "now" for almost any hour
    # the suite might run at, without spilling past midnight into the next
    # service day, which is a different code path.
    schedule, name = make_schedule(
        calendar=[_service_running_today()],
        trips=[_trip_at("T1", "23:50:00", "23:59:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name))

    assert result, "expected a departure for a service running today"
    assert result["origin_stop_name"] == "Origin"
    assert result["destination_stop_name"] == "Destination"
    assert result["trip_id"] == "T1"
    assert result["day"] == "today"


async def test_returns_empty_dict_when_no_service_runs_today(
    hass, make_schedule, make_data
):
    """No service today yields ``{}`` rather than raising.

    Pins existing behaviour, and matters because the caller assigns this straight
    into the coordinator's data. Issue #5 describes setup failing outright when
    nothing runs today, so the empty case has to stay quiet and typed.
    """
    never = CalendarEntry(
        service_id="S1",
        monday=0,
        tuesday=0,
        wednesday=0,
        thursday=0,
        friday=0,
        saturday=0,
        sunday=0,
    )
    schedule, name = make_schedule(
        calendar=[never], trips=[_trip_at("T1", "23:50:00", "23:59:00")]
    )
    result = get_next_departure(hass, make_data(schedule, name))

    assert result == {}


async def test_unknown_origin_yields_empty_dict(hass, make_schedule, make_data):
    """A stop name that matches nothing is not an error.

    Pins existing behaviour. Feeds get republished with renamed stops, so this
    happens in normal operation rather than only through misconfiguration.
    """
    schedule, name = make_schedule(
        calendar=[_service_running_today()],
        trips=[_trip_at("T1", "23:50:00", "23:59:00")],
    )
    data = make_data(schedule, name, origin="Nowhere In Particular")
    assert get_next_departure(hass, data) == {}


async def test_offset_moves_the_window_forward(
    hass, make_schedule, make_data, fake_clock
):
    """``offset`` shifts "now", so a departure inside the offset is skipped.

    Pins existing behaviour. The offset exists so a user can exclude departures
    they could not physically reach, which only works if it actually filters.

    The clock is pinned because this test needs 90 minutes of headroom before
    midnight: a departure 90 minutes out rolls into the next service day if the
    run starts after 22:30, which is a different code path. It used to call
    ``pytest.skip`` in that window, so on a nightly schedule the offset filter
    was simply untested for part of the year -- silently, and in exactly the way
    that makes a green run mean less than it appears to.
    """
    # Home Assistant's clock, not the process's. The test runner pins TZ=UTC so
    # that a faked instant is unambiguous, which makes a naive now() differ from
    # the timezone the feed and the integration are working in.
    import homeassistant.util.dt as dt_util

    fake_clock("2026-07-27 16:00:00")  # midday in America/Toronto
    now = dt_util.now()
    soon = (now + datetime.timedelta(minutes=20)).strftime("%H:%M:00")
    later = (now + datetime.timedelta(minutes=90)).strftime("%H:%M:00")

    schedule, name = make_schedule(
        calendar=[_service_running_today()],
        trips=[
            _trip_at("SOON", soon, soon),
            _trip_at("LATER", later, later),
        ],
    )

    # With no offset the imminent departure wins.
    assert get_next_departure(hass, make_data(schedule, name))["trip_id"] == "SOON"

    # With a 45 minute offset it is behind the window and the later one wins.
    data = make_data(schedule, name, offset=45)
    assert get_next_departure(hass, data)["trip_id"] == "LATER"

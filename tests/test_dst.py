"""Daylight-saving and offset transitions.

These tests need the clock pinned to specific instants, so they require
libfaketime and run through ``scripts/run-tests.sh``. Without it they skip; see
the ``fake_clock`` fixture.

Why this file is not just "two Sundays a year"
----------------------------------------------

The obvious cases -- spring forward, fall back -- are only part of it. Real
timezones do considerably stranger things, and a GTFS integration converting local
clock times to instants meets all of them:

**Vancouver, 2026-03-08.** Spring forward. 02:00 PST becomes 03:00 PDT, so local
times between 02:00 and 03:00 do not exist that day. A timetable that lists a
02:30 departure on a spring-forward date is describing a moment that never occurs.
Also relevant: tzdata has Vancouver making only *one* transition in 2026, because
British Columbia legislated permanent DST, so a naive "two transitions a year"
assumption is already wrong for the city the maintainer was simulating.

**Toronto, 2026-11-01.** Fall back. 02:00 EDT becomes 01:00 EST, so 01:30 happens
twice, ninety minutes apart in absolute terms. Converting a local time to an
instant is genuinely ambiguous, and Python resolves it with ``fold``.

**Lord Howe Island, 2026-04-05.** DST of **thirty minutes**, +11:00 to +10:30.
Any arithmetic assuming DST shifts by a whole hour is wrong here.

**Chatham Islands.** Base offset **+13:45**, DST **+12:45**. Sub-hour offset and
DST at once, at close to the eastern extreme.

**Casablanca, 2026.** Morocco runs permanent +01:00 but suspends it for Ramadan,
so the transitions run *backwards* relative to the northern-hemisphere norm:
+01:00 to +00:00 on 15 February, back on 22 March. Because they follow the lunar
calendar they drift about eleven days earlier each year -- 05-05 in 2019, 02-15 in
2026, 01-18 in 2032 -- and in 2029 one lands on 30 December, giving that calendar
year three transitions rather than two.

**Kathmandu.** +05:45 permanently. No DST at all, but a sub-hour offset that
breaks any assumption that offsets are whole hours.

The invariant under test
------------------------

All of these reduce to one property: a departure listed in the feed at a given
local clock time must come back as an instant that *is* that local time in the
agency's timezone, using the offset actually in force on that date. If the code
mixes up which offset applies, the returned timestamp is wrong by the size of the
transition -- an hour, or thirty minutes, or forty-five.
"""

from __future__ import annotations

import datetime
import zoneinfo

import pytest

from custom_components.gtfs2.gtfs_helper import get_next_departure

from .fixtures.gtfs_feed import CalendarEntry, Trip

#: (timezone, UTC instant to pin, expected local offset, description)
#:
#: The instants are chosen to sit shortly *before* a departure later the same
#: local day, so the query has something ahead of "now" to return.
TRANSITION_CASES = [
    (
        "America/Vancouver",
        "2026-03-08 18:00:00",
        "-0700",
        "after spring forward (PDT); BC has only one transition in 2026",
    ),
    (
        "America/Vancouver",
        "2026-03-08 08:00:00",
        "-0800",
        "before spring forward, same local day (PST)",
    ),
    (
        "America/Toronto",
        "2026-11-01 04:00:00",
        "-0400",
        "before fall back (EDT), during the first pass of the repeated hour",
    ),
    (
        "America/Toronto",
        "2026-11-01 08:00:00",
        "-0500",
        "after fall back (EST)",
    ),
    (
        "Australia/Lord_Howe",
        "2026-04-04 09:00:00",
        "+1100",
        "before the thirty-minute DST change",
    ),
    (
        "Australia/Lord_Howe",
        "2026-04-06 00:00:00",
        "+1030",
        "after the thirty-minute DST change",
    ),
    (
        "Pacific/Chatham",
        "2026-04-04 00:00:00",
        "+1345",
        "sub-hour offset, before transition",
    ),
    (
        "Pacific/Chatham",
        "2026-04-06 00:00:00",
        "+1245",
        "sub-hour offset, after transition",
    ),
    (
        "Africa/Casablanca",
        "2026-02-10 09:00:00",
        "+0100",
        "before the Ramadan suspension",
    ),
    (
        "Africa/Casablanca",
        "2026-02-20 09:00:00",
        "+0000",
        "during the Ramadan suspension, offset reduced",
    ),
    (
        "Africa/Casablanca",
        "2026-03-25 09:00:00",
        "+0100",
        "after the Ramadan suspension ends",
    ),
    (
        "Asia/Kathmandu",
        "2026-06-01 04:00:00",
        "+0545",
        "permanent sub-hour offset, no DST",
    ),
    (
        "Pacific/Kiritimati",
        "2026-06-01 04:00:00",
        "+1400",
        "eastern extreme, UTC+14",
    ),
]


def _all_week(service_id: str = "S1") -> CalendarEntry:
    return CalendarEntry(
        service_id=service_id,
        monday=1,
        tuesday=1,
        wednesday=1,
        thursday=1,
        friday=1,
        saturday=1,
        sunday=1,
        start_date="20200101",
        end_date="20351231",
    )


def _trip(trip_id: str, depart: str) -> Trip:
    hour, minute, _ = depart.split(":")
    arrive = "%02d:%s:00" % (int(hour) + 1, minute)
    return Trip(
        trip_id=trip_id,
        service_id="S1",
        stop_times=[("STOP_A", depart, depart), ("STOP_B", arrive, arrive)],
    )


@pytest.mark.parametrize(
    "timezone,utc_instant,expected_offset,description",
    TRANSITION_CASES,
    ids=[f"{tz}-{desc[:28]}" for tz, _, _, desc in TRANSITION_CASES],
)
async def test_departure_keeps_its_local_clock_time_across_offset_changes(
    hass,
    make_schedule,
    make_data,
    fake_clock,
    timezone,
    utc_instant,
    expected_offset,
    description,
):
    """A scheduled local time round-trips to the right instant, whatever the offset.

    Pins existing behaviour across thirteen instants spanning whole-hour DST,
    thirty-minute DST, forty-five-minute offsets, a lunar-calendar transition that
    runs backwards, and UTC+14.

    The feed lists a departure at 22:30 local. Whatever the offset in force, the
    returned UTC timestamp converted back into the agency timezone must read 22:30.
    A mishandled transition shows up as a timestamp off by exactly the size of the
    transition, which this catches regardless of its size.
    """
    fake_clock(utc_instant)
    await hass.config.async_set_time_zone(timezone)

    zone = zoneinfo.ZoneInfo(timezone)
    local_now = datetime.datetime.now(datetime.timezone.utc).astimezone(zone)

    # Sanity-check the scenario itself before trusting the assertion below. If the
    # offset is not what the case claims, the case is wrong, not the integration.
    assert local_now.strftime("%z") == expected_offset, (
        f"scenario error: at {utc_instant} UTC, {timezone} is "
        f"{local_now.strftime('%z')}, not {expected_offset} ({description})"
    )

    # A departure later the same local day, so it is ahead of the pinned "now".
    if local_now.hour >= 22:
        pytest.skip("pinned instant leaves no room before midnight local")

    schedule, name = make_schedule(
        agency_timezone=timezone,
        calendar=[_all_week()],
        trips=[_trip("EVENING", "22:30:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name))

    assert result, (
        f"no departure returned for {timezone} at {utc_instant} UTC ({description})"
    )
    assert result["trip_id"] == "EVENING"

    stamps = result.get("next_departures") or []
    assert stamps, "next_departures was empty"

    returned = datetime.datetime.fromisoformat(stamps[0]).astimezone(zone)
    assert returned.strftime("%H:%M") == "22:30", (
        f"a 22:30 local departure came back as {returned.strftime('%H:%M')} "
        f"({returned.strftime('%z')}) in {timezone} at {utc_instant} UTC. "
        f"Case: {description}. The offset in force appears to have been applied "
        "incorrectly."
    )
    assert returned.date() == local_now.date(), (
        f"the departure moved to {returned.date()}, expected {local_now.date()} "
        f"in {timezone} ({description})"
    )


async def test_departure_during_the_repeated_hour_is_unambiguous(
    hass, make_schedule, make_data, fake_clock
):
    """Fall back: a departure inside the repeated hour resolves to one instant.

    Toronto, 2026-11-01. 02:00 EDT becomes 01:00 EST, so 01:30 local occurs twice,
    ninety minutes apart in absolute terms. A feed listing 01:30 is ambiguous, and
    the integration has to pick one. It must pick *an* instant, and one that really
    reads 01:30 locally, rather than producing something an hour out.

    Pins existing behaviour. GTFS has no way to disambiguate, so either choice is
    defensible; silently returning 00:30 or 02:30 is not.
    """
    fake_clock("2026-11-01 03:00:00")  # 23:00 on 2026-10-31 EDT, before the change
    await hass.config.async_set_time_zone("America/Toronto")

    zone = zoneinfo.ZoneInfo("America/Toronto")
    schedule, name = make_schedule(
        agency_timezone="America/Toronto",
        calendar=[_all_week()],
        # 25:30 as GTFS expresses it: 01:30 on the morning after the service date,
        # which on this date falls inside the repeated hour.
        trips=[_trip("REPEATED", "25:30:00")],
    )
    # include_tomorrow is required for a >24:00 departure; see
    # test_post_midnight_regression below for why that is intended behaviour.
    result = get_next_departure(hass, make_data(schedule, name, include_tomorrow=True))

    assert result, "no departure returned across the fall-back boundary"
    stamps = result.get("next_departures") or []
    assert stamps, "next_departures was empty"

    returned = datetime.datetime.fromisoformat(stamps[0]).astimezone(zone)
    assert returned.strftime("%H:%M") == "01:30", (
        f"a 25:30 GTFS time on a fall-back date came back as "
        f"{returned.strftime('%H:%M %z')}; it should read 01:30 local whichever "
        "of the two 01:30s was chosen"
    )
    assert returned.strftime("%z") in ("-0400", "-0500"), (
        f"unexpected offset {returned.strftime('%z')}: the repeated hour is "
        "either EDT or EST, nothing else"
    )


async def test_casablanca_transitions_are_not_assumed_to_be_march_and_october(
    hass, make_schedule, make_data, fake_clock
):
    """Morocco's transitions are lunar-driven and run backwards.

    Sits either side of the 2026-02-15 change, where the offset *decreases* from
    +01:00 to +00:00 -- the reverse of the northern-hemisphere pattern, and in
    February rather than March.

    Pins existing behaviour, and documents the assumption to avoid: transition
    dates are not fixed to particular months, do not always number two per calendar
    year (2029 has three), and do not always move the clock forward in spring.
    """
    zone = zoneinfo.ZoneInfo("Africa/Casablanca")
    await hass.config.async_set_time_zone("Africa/Casablanca")

    observed = {}
    for instant in ("2026-02-14 12:00:00", "2026-02-16 12:00:00"):
        fake_clock(instant)
        schedule, name = make_schedule(
            agency_timezone="Africa/Casablanca",
            calendar=[_all_week()],
            trips=[_trip("MIDDAY", "18:00:00")],
        )
        result = get_next_departure(hass, make_data(schedule, name))
        assert result, f"no departure returned at {instant} UTC in Casablanca"
        stamps = result.get("next_departures") or []
        assert stamps
        returned = datetime.datetime.fromisoformat(stamps[0]).astimezone(zone)
        observed[instant] = returned.strftime("%H:%M %z")
        assert returned.strftime("%H:%M") == "18:00", (
            f"an 18:00 local departure came back as {returned.strftime('%H:%M')} "
            f"at {instant} UTC in Casablanca"
        )

    before, after = observed["2026-02-14 12:00:00"], observed["2026-02-16 12:00:00"]
    assert before.endswith("+0100"), f"expected +0100 before the change, got {before}"
    assert after.endswith("+0000"), f"expected +0000 after the change, got {after}"


async def test_post_midnight_departure_regression_issue_36(
    hass, make_schedule, make_data, fake_clock
):
    """Regression guard for issue #36, fixed in 0.3.9.

    A feed listing a departure past 24:00 -- legal GTFS for a trip continuing into
    the small hours -- was being dropped: the entity state carried today's date
    while the attribute held tomorrow's, and after midnight the integration moved
    on to the next service day, skipping the trip entirely.

    Worth noting how it was verified at the time. From the closing comment:

        "Fixed in 0.3.9... I used the 'offset' for testing as I will not wait for
        almost midnight :)"

    Faking the scenario through the ``offset`` parameter works, but it tests the
    offset arithmetic as much as the midnight handling, and it cannot reach the
    moment *after* midnight where the reported symptom actually appeared. With the
    clock pinned, the test simply is at 23:00, and can also be at 00:30.

    ``include_tomorrow`` is set because a >24:00 departure falls on the following
    calendar date and the integration requires the flag for those. That is intended
    rather than a defect: the reporter in #36 had it enabled too.
    """
    zone = zoneinfo.ZoneInfo("America/Toronto")

    # 23:00 local, on an ordinary date with no transition involved.
    fake_clock("2026-06-10 03:00:00")
    await hass.config.async_set_time_zone("America/Toronto")
    schedule, name = make_schedule(
        agency_timezone="America/Toronto",
        calendar=[_all_week()],
        trips=[_trip("LATE", "25:30:00")],
    )
    result = get_next_departure(hass, make_data(schedule, name, include_tomorrow=True))

    assert result, (
        "a 25:30 departure two and a half hours away was not returned at 23:00 "
        "local; this is the symptom of issue #36"
    )
    stamps = result.get("next_departures") or []
    assert stamps
    returned = datetime.datetime.fromisoformat(stamps[0]).astimezone(zone)

    assert returned.strftime("%H:%M") == "01:30", (
        f"a 25:30 GTFS time should read 01:30 local, got {returned.strftime('%H:%M')}"
    )
    # The departure belongs to tomorrow's calendar date even though it is today's
    # service. Reporting today's date here was half of what #36 described.
    assert returned.date() == datetime.date(2026, 6, 10), (
        f"the departure was dated {returned.date()}, expected 2026-06-10: a 25:30 "
        "trip on 2026-06-09 arrives at 01:30 the following morning"
    )

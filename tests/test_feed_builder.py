"""Tests for the synthetic feed builder itself.

These come first deliberately. Every other test in the suite trusts that
``build_feed`` produces something pygtfs will accept, so a fault here would
surface as confusing failures elsewhere. They also need no Home Assistant
harness, which makes them the fastest way to tell whether the environment is
wired up at all.
"""

from __future__ import annotations

import datetime
import zipfile

import pygtfs
import pytest
from sqlalchemy import text

from .fixtures.gtfs_feed import CalendarEntry, Route, Stop, Trip, build_feed


def test_default_feed_contains_the_required_files(tmp_path):
    """A feed with no arguments is still a valid GTFS archive."""
    path = build_feed(tmp_path / "feed.zip")
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
    # These six are what pygtfs needs to produce a departure. calendar_dates.txt
    # and feed_info.txt are optional and deliberately absent by default.
    assert {
        "agency.txt",
        "stops.txt",
        "routes.txt",
        "trips.txt",
        "stop_times.txt",
        "calendar.txt",
    } <= names
    assert "calendar_dates.txt" not in names
    assert "feed_info.txt" not in names


def test_calendar_can_be_omitted_entirely(tmp_path):
    """calendar.txt is optional in GTFS when calendar_dates.txt carries service.

    This is the feed shape behind issue #164 and is how several European
    agencies publish, so the builder has to be able to produce it.
    """
    path = build_feed(
        tmp_path / "feed.zip",
        calendar=None,
        calendar_dates=[("S1", "20260728", 1)],
    )
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
    assert "calendar.txt" not in names
    assert "calendar_dates.txt" in names


def test_agency_id_can_be_absent(tmp_path):
    """agency_id is optional when a feed has exactly one agency.

    Issue #132 concerns handling of feeds that omit it, so the builder needs to
    be able to produce that shape rather than only well-populated feeds.
    """
    path = build_feed(tmp_path / "feed.zip", agency_id=None)
    with zipfile.ZipFile(path) as archive:
        agency = archive.read("agency.txt").decode()
    assert "agency_id" not in agency.splitlines()[0]


def test_pygtfs_loads_the_default_feed(tmp_path):
    """The whole suite depends on pygtfs accepting what we generate."""
    zip_path = build_feed(tmp_path / "feed.zip")
    schedule = pygtfs.Schedule(str(tmp_path / "feed.sqlite"))
    pygtfs.append_feed(schedule, str(zip_path))

    assert len(schedule.agencies) == 1
    assert len(schedule.stops) == 2
    assert len(schedule.routes) == 1
    assert len(schedule.trips) == 1
    assert len(schedule.stop_times) == 2
    schedule.engine.dispose()


def test_pygtfs_anchors_stop_times_on_the_unix_epoch(tmp_path):
    """Characterise how pygtfs represents GTFS clock times. This underpins #164.

    GTFS stop times are a local clock offset from the start of the service day
    and may legally exceed 24:00:00 for a trip that continues past midnight.
    pygtfs stores them as a *datetime anchored on the Unix epoch* rather than as
    a duration, so:

        08:00:00  ->  1970-01-01 08:00:00
        25:10:00  ->  1970-01-02 01:10:00

    The date component therefore carries the only signal that a departure falls
    on the following service day. ``get_next_departure`` relies on exactly this,
    comparing ``origin_depart_date`` against the literal ``'1970-01-01'``, and
    that comparison is what issue #164 is about. Pinning the representation here
    means a pygtfs upgrade that changed it would fail loudly in one obvious
    place rather than silently mis-attributing departures.
    """
    zip_path = build_feed(
        tmp_path / "feed.zip",
        trips=[
            Trip(
                trip_id="EARLY",
                service_id="S1",
                stop_times=[
                    ("STOP_A", "08:00:00", "08:00:00"),
                    ("STOP_B", "08:30:00", "08:30:00"),
                ],
            ),
            Trip(
                trip_id="LATE",
                service_id="S1",
                stop_times=[
                    ("STOP_A", "25:10:00", "25:10:00"),
                    ("STOP_B", "25:40:00", "25:40:00"),
                ],
            ),
        ],
    )
    schedule = pygtfs.Schedule(str(tmp_path / "feed.sqlite"))
    pygtfs.append_feed(schedule, str(zip_path))

    # View 1: through the ORM, where the column type yields a timedelta.
    orm = {
        (st.trip_id, st.stop_sequence): st.departure_time for st in schedule.stop_times
    }
    assert orm[("EARLY", 1)] == datetime.timedelta(hours=8)
    assert orm[("LATE", 1)] == datetime.timedelta(days=1, hours=1, minutes=10)

    # View 2: through raw SQL, which is what gtfs_helper actually issues. Here
    # the same value is a datetime string anchored on the epoch, and the date
    # component is the only marker that a departure belongs to the next service
    # day. This is the representation #164 depends on.
    with schedule.engine.connect() as connection:
        rows = dict(
            connection.execute(
                text(
                    "SELECT trip_id, date(departure_time) FROM stop_times "
                    "WHERE stop_sequence = 1"
                )
            ).all()
        )
    assert rows["EARLY"] == "1970-01-01"
    assert rows["LATE"] == "1970-01-02"

    schedule.engine.dispose()


@pytest.mark.parametrize(
    "timezone",
    ["America/Toronto", "Europe/Paris", "Australia/Sydney", "America/Los_Angeles"],
)
def test_agency_timezone_round_trips(tmp_path, timezone):
    """Agency timezone drives the local-versus-UTC handling in issue #166.

    Sydney and Los Angeles are included on purpose: they sit either side of UTC,
    so a date computed in UTC and one computed locally disagree for part of
    every day in opposite directions.
    """
    zip_path = build_feed(tmp_path / f"{timezone.replace('/', '_')}.zip", agency_timezone=timezone)
    schedule = pygtfs.Schedule(str(tmp_path / "feed.sqlite"))
    pygtfs.append_feed(schedule, str(zip_path))

    assert schedule.agencies[0].agency_timezone == timezone
    schedule.engine.dispose()


def test_multiple_routes_stops_and_services(tmp_path):
    """The builder has to express more than the single-trip default."""
    zip_path = build_feed(
        tmp_path / "feed.zip",
        stops=[Stop("A", "Alpha"), Stop("B", "Bravo"), Stop("C", "Charlie")],
        routes=[Route(route_id="R1"), Route(route_id="R2", route_short_name="2")],
        calendar=[
            CalendarEntry(service_id="WEEKDAY"),
            CalendarEntry(service_id="WEEKEND", monday=0, tuesday=0, wednesday=0,
                          thursday=0, friday=0, saturday=1, sunday=1),
        ],
        trips=[
            Trip("T1", "WEEKDAY", route_id="R1",
                 stop_times=[("A", "08:00:00", "08:00:00"), ("B", "08:30:00", "08:30:00")]),
            Trip("T2", "WEEKEND", route_id="R2",
                 stop_times=[("B", "10:00:00", "10:00:00"), ("C", "10:45:00", "10:45:00")]),
        ],
    )
    schedule = pygtfs.Schedule(str(tmp_path / "feed.sqlite"))
    pygtfs.append_feed(schedule, str(zip_path))

    assert len(schedule.routes) == 2
    assert len(schedule.stops) == 3
    assert {s.service_id for s in schedule.services} == {"WEEKDAY", "WEEKEND"}
    schedule.engine.dispose()

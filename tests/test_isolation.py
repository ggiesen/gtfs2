"""Guards on test isolation itself.

These exist because the suite was briefly broken in a way that produced
*plausible but wrong* results rather than errors, which is the worst failure mode
a test suite can have.

Two properties combine badly:

* ``pygtfs.append_feed`` appends to whatever database it is given. It does not
  replace, and it does not complain about pre-existing data.
* ``hass.config.path()`` points at a directory shared by the entire session,
  inside the installed ``pytest_homeassistant_custom_component`` package, which
  nothing cleans up.

Given both, any harness that reuses a datasource path silently accumulates every
feed the session has built. Tests then read other tests' trips and report
failures that have nothing to do with the code under test -- or worse, pass
because someone else's data happened to satisfy the assertion.

That is not hypothetical: while writing this suite, a test asserting "a service
with every weekday disabled yields no departures" failed and looked like a
genuine defect. It was another test's feed.
"""

from __future__ import annotations

from pathlib import Path

from .fixtures.gtfs_feed import Trip


def _trip(trip_id: str) -> Trip:
    return Trip(
        trip_id=trip_id,
        service_id="S1",
        stop_times=[("STOP_A", "08:00:00", "08:00:00"), ("STOP_B", "08:30:00", "08:30:00")],
    )


async def test_datasource_directory_starts_empty(hass, gtfs_dir):
    """Each test gets a datasource directory of its own, with nothing in it."""
    directory = Path(hass.config.path(gtfs_dir))
    assert directory.is_dir()
    assert list(directory.iterdir()) == [], (
        f"{directory} was not empty at test start; a previous test's feeds are "
        "visible and pygtfs will append to them"
    )


async def test_two_feeds_in_one_test_do_not_bleed_into_each_other(
    hass, make_schedule
):
    """Separate calls within a single test get separate databases.

    The fixture disambiguates repeat calls with a counter. If that regressed, the
    second feed would contain three trips rather than two.
    """
    first, _ = make_schedule(trips=[_trip("A")])
    second, _ = make_schedule(trips=[_trip("B"), _trip("C")])

    assert {t.trip_id for t in first.trips} == {"A"}
    assert {t.trip_id for t in second.trips} == {"B", "C"}


async def test_feed_contents_match_exactly_what_was_requested(hass, make_schedule):
    """A freshly built feed contains only the rows the test asked for.

    This is the property the whole suite depends on. ``make_schedule`` asserts it
    internally on every call; this test makes the guarantee visible and gives it a
    name, so a future change that removes the internal assertion fails here.
    """
    schedule, _ = make_schedule(trips=[_trip("ONLY")])

    assert len(schedule.trips) == 1
    assert schedule.trips[0].trip_id == "ONLY"
    # Two stops per trip, from the default stop_times above.
    assert len(schedule.stop_times) == 2

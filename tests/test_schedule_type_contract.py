"""What happens when ``_data["schedule"]`` is not a Schedule.

``get_gtfs`` has five return shapes::

    return "extracting"      # twice
    return "no_zip_file"
    return "no_data_file"
    return                   # bare: None, "only dates in the future"
    return gtfs              # a pygtfs.Schedule

The coordinator assigns whatever comes back straight into ``_data["schedule"]``
without inspecting it, and ``get_next_departure`` then does::

    schedule = _data["schedule"]
    ...
    schedule.engine.connect()

So four of those five shapes reach SQLAlchemy as a string or ``None``.

One is guarded, and only incidentally: the coordinator calls ``check_extracting``,
which probes the filesystem for a ``.sqlite-journal`` and returns early. That
happens to cover the "extracting" case because the marker file exists at the same
time. It does nothing for ``no_zip_file``, ``no_data_file`` or ``None``.

Reachability is narrow -- it needs the datasource directory to have been emptied
under a configured entry, for instance a partial restore, or a feed whose dates
are entirely in the future -- but the failure mode is a traceback in the update
loop rather than a sensor going unavailable, and the cause is a long way from the
symptom.

These tests record the current behaviour rather than asserting a fix, because
which fix to apply is the maintainer's call. Two options were offered in the
discussion on #169: a type guard at the top of ``get_next_departure`` returning
``{}`` when the schedule is not a ``Schedule``, which also covers the pre-existing
cases; or keeping the failure path returning ``"extracting"`` so the existing
guard catches it, which preserves today's behaviour but misdescribes what
happened. The tests below are written so that either fix turns them green.
"""

from __future__ import annotations

import pytest

from custom_components.gtfs2.gtfs_helper import get_next_departure

#: Every non-Schedule value ``get_gtfs`` can hand back.
NON_SCHEDULE_RETURNS = ["no_zip_file", "no_data_file", "extracting", None]


@pytest.mark.parametrize("sentinel", NON_SCHEDULE_RETURNS, ids=lambda v: str(v))
async def test_non_schedule_in_data_does_not_raise(
    hass, make_schedule, make_data, sentinel
):
    """A sentinel in place of a Schedule should degrade quietly, not raise.

    CURRENTLY FAILS for the string cases and for ``None``: they reach
    ``schedule.engine`` and raise ``AttributeError``. A sensor update then dies
    with a traceback naming SQLAlchemy, which gives no hint that the real problem
    is a datasource that failed to download.

    Returning ``{}`` is the behaviour the rest of the function already uses for
    "nothing to report" -- there are three such returns -- so the empty dict is an
    established idiom here rather than a new convention.
    """
    # Build a real feed so the datasource directory and file exist; only the
    # schedule value is replaced. This isolates the type contract from any
    # missing-file behaviour.
    schedule, name = make_schedule(trips=[])
    data = make_data(schedule, name)
    # Replace after construction: make_data takes the schedule positionally, so
    # passing it as an override collides with the parameter.
    data["schedule"] = sentinel

    result = get_next_departure(hass, data)

    assert result == {}, (
        f"a schedule of {sentinel!r} should yield an empty result, got "
        f"{type(result).__name__}"
    )


async def test_a_real_schedule_still_works(hass, make_schedule, make_data):
    """Control: the guard above must not swallow legitimate schedules.

    A type check written carelessly -- ``isinstance`` against the wrong class, or a
    truthiness test -- would make every departure vanish. This is the test that
    would catch that.
    """
    from .fixtures.gtfs_feed import CalendarEntry, Trip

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
        calendar=[every_day],
        trips=[
            Trip(
                trip_id="T1",
                service_id="S1",
                stop_times=[
                    ("STOP_A", "23:50:00", "23:50:00"),
                    ("STOP_B", "23:59:00", "23:59:00"),
                ],
            )
        ],
    )
    result = get_next_departure(hass, make_data(schedule, name))
    assert result.get("trip_id") == "T1"

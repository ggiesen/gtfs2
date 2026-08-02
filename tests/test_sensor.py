"""Sensor entities: how coordinator data becomes state and attributes.

``sensor.py`` was at 0% coverage. It is the last stage of the pipeline -- whatever
``gtfs_helper`` and ``gtfs_rt_helper`` produce only reaches the user if this file
renders it -- so it is where a correct query can still surface as a broken entity.

The departure sensor's ``_update_attrs`` is a single 330 line method carrying
``# noqa: C901 PLR0911``: too complex, too many returns. Those eleven exit points
are the subject of several tests below, because an early return skips the
initialisation that later code and the ``icon`` property assume has happened.

Tests marked FAILS ON MAIN are reproductions.
"""

from __future__ import annotations

import logging

import homeassistant.util.dt as dt_util
import pytest
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gtfs2.const import (
    ATTR_NEXT_RT,
    ATTR_NEXT_RT_DELAYS,
    ATTR_RT_UPDATED_AT,
    DOMAIN,
)
from custom_components.gtfs2.gtfs_helper import get_next_departure
from custom_components.gtfs2.sensor import GTFSDepartureSensor, GTFSLocalStopSensor

from .fixtures.gtfs_feed import CalendarEntry, Route, Trip

_LOGGER = logging.getLogger(__name__)


def _every_day(service_id: str = "S1") -> CalendarEntry:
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


@pytest.fixture
def make_coordinator(hass):
    """A real ``DataUpdateCoordinator`` with ``data`` set to whatever is passed.

    The sensors subclass ``CoordinatorEntity``, which needs a genuine coordinator
    for listener registration. Only ``.data`` matters to the code under test, so
    the update method is never called.
    """

    def _make(**data):
        # config_entry must be passed to the constructor, not assigned after it.
        # Newer Home Assistant resolves it from a ContextVar when omitted and
        # raises outside a config-entry setup context ("Detected code that relies
        # on ContextVar, but should pass the config entry explicitly").
        #
        # Worth noting for the integration itself: both coordinators in
        # coordinator.py call super().__init__() without config_entry and then set
        # self.config_entry afterwards. That still works, because the ContextVar is
        # populated during real entry setup, but it is the pattern Home Assistant
        # is deprecating. Passing it through would be a small, safe change.
        entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
        entry.add_to_hass(hass)
        coordinator = DataUpdateCoordinator(
            hass,
            _LOGGER,
            name="gtfs2-test",
            update_method=None,
            config_entry=entry,
        )
        payload = {
            "name": "Test Sensor",
            "file": "test_feed",
            "extracting": False,
            "origin": "Origin",
            "destination": "Destination",
            "include_tomorrow": False,
            "offset": 0,
            "route_type": "2",
            "schedule": None,
            "next_departure": None,
            "next_departure_realtime_attr": None,
            "gtfs_updated_at": "2026-07-27T12:00:00+00:00",
            "device_tracker_id": "device_tracker.phone",
            # Required, not optional: the sensor hard-subscripts data["alert"]
            # where it uses .get() for everything around it. The coordinator seeds
            # it to {} in its base dict, so this mirrors production rather than
            # papering over a gap. See test_alert_key_is_a_hard_dependency.
            "alert": {},
        }
        payload.update(data)
        coordinator.data = payload
        return coordinator

    return _make


@pytest.fixture
def departure_coordinator(hass, make_schedule, make_data, make_coordinator):
    """A coordinator carrying a real departure computed from a real feed.

    Running the actual query rather than hand-writing a ``next_departure`` dict
    keeps the sensor tests honest: if ``get_next_departure`` changes the shape of
    what it returns, these tests notice instead of asserting against a stale
    fixture that no longer resembles production data.
    """

    def _make(**overrides):
        schedule, name = make_schedule(
            calendar=[_every_day()],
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
        departure = get_next_departure(hass, make_data(schedule, name))
        assert departure, "precondition: the feed should yield a departure"
        return make_coordinator(
            schedule=schedule, next_departure=departure, **overrides
        )

    return _make


# --------------------------------------------------------------------------
# The departure sensor
# --------------------------------------------------------------------------


async def test_departure_sensor_surfaces_the_departure(hass, departure_coordinator):
    """Baseline: a real departure becomes state and attributes.

    Pins existing behaviour. If this breaks the sensor is not rendering at all and
    the remaining tests are uninterpretable.
    """
    sensor = GTFSDepartureSensor(departure_coordinator())

    assert sensor.name == "Test Sensor"
    assert sensor.unique_id == "gtfs-Test Sensor"
    assert sensor.native_value is not None, "the sensor should have a timestamp state"
    assert sensor.extra_state_attributes, "no attributes were produced"
    assert sensor.icon


async def test_departure_sensor_reports_route_and_trip_detail(
    hass, departure_coordinator
):
    """Route, trip and agency are looked up from the schedule and exposed.

    Pins existing behaviour. These lookups index ``[0]`` on the query result
    without checking it is non-empty, so they are worth having under test before
    anyone refactors them.
    """
    attrs = GTFSDepartureSensor(departure_coordinator()).extra_state_attributes

    # Keys are prefixed by table, and the prefix is not stripped from the column
    # name, so the route's id is "route_route_id" rather than "route_id".
    assert attrs["route_route_id"] == "R1"
    assert attrs["route_route_long_name"] == "Test Route"
    assert attrs["trip_service_id"] == "S1"
    assert attrs["agency_agency_name"] == "Test Transit"

    # route_type is decoded to a human label alongside the raw code.
    assert attrs["route_route_type"] == "2"
    assert attrs["route_type_name"] == "Rail"

    assert attrs["origin_station_stop_id"] == "STOP_A"
    assert attrs["destination_station_stop_id"] == "STOP_B"


async def test_empty_columns_surface_as_the_string_None(hass, departure_coordinator):
    """Unset feed columns render as the literal string "None", inconsistently.

    Pins a wart rather than asserting a fix. ``dict_for_table`` stringifies every
    column value, so a GTFS field the agency left blank arrives in the frontend as
    the four-character string ``"None"`` rather than as an empty value::

        'agency_agency_email': 'None'
        'route_route_color': 'None'

    A template testing ``is none`` or ``| default(...)`` will not fire, and the
    string is rendered to the user as-is. Most optional GTFS columns are blank in
    most feeds, so this is the common case, not an edge case.

    The inconsistency is the sharper part: values that do not pass through
    ``dict_for_table`` keep a real ``None``, so the same absence is represented two
    different ways in one attribute dict, and a template cannot handle both with
    one expression.
    """
    attrs = GTFSDepartureSensor(departure_coordinator()).extra_state_attributes

    # Columns routed through dict_for_table: stringified.
    assert attrs["agency_agency_email"] == "None"
    assert attrs["route_route_color"] == "None"

    # Set directly, bypassing dict_for_table: a real None.
    assert attrs["destination_station_time_zone"] is None


async def test_alert_key_is_a_hard_dependency(hass, departure_coordinator):
    """``coordinator.data["alert"]`` is subscripted, not ``.get()``.

    Pins a coupling that is easy to break. Alerts are read as::

        self.coordinator.data["alert"].get("origin_stop_alert", "no info")

    -- a hard subscript feeding a defaulted lookup, where every neighbouring read
    uses ``.get()`` on the outer dict too. It works because the coordinator seeds
    ``"alert": {}`` in its base dict, so this is a contract between the two files
    rather than a live bug. Recording it means a future coordinator change that
    stops seeding the key fails here, naming the cause, instead of surfacing as a
    ``KeyError`` in entity rendering.
    """
    attrs = GTFSDepartureSensor(departure_coordinator()).extra_state_attributes
    assert attrs["origin_stop_alert"] == "no info"

    coordinator = departure_coordinator()
    coordinator.data["alert"] = {"origin_stop_alert": "Escalator out"}
    attrs = GTFSDepartureSensor(coordinator).extra_state_attributes
    assert attrs["origin_stop_alert"] == "Escalator out"

    coordinator = departure_coordinator()
    del coordinator.data["alert"]
    with pytest.raises(KeyError):
        GTFSDepartureSensor(coordinator)


async def test_sensor_constructed_while_extracting_raises_on_icon(
    hass, make_coordinator
):
    """FAILS ON MAIN -- the icon property raises when built during extraction.

    ``_update_attrs`` returns early when the coordinator reports ``extracting``::

        if self.coordinator.data["extracting"]:
            self._attr_native_value = None
            return                       # <-- bare return, line 139

        ...
        self._icon = ICON                # <-- line 150, never reached

    ``self._icon`` is assigned eleven lines *after* that return, and the ``icon``
    property does nothing but ``return self._icon``. So a sensor constructed while
    the datasource is still extracting has no ``_icon`` attribute at all, and the
    first thing Home Assistant does with a new entity is read its properties.
    The result is ``AttributeError`` from a property, during entity addition.

    This is reachable on a normal first setup: ``async_setup_entry`` awaits
    ``async_config_entry_first_refresh`` and then constructs the sensor
    unconditionally. Extraction of a large feed routinely outlives that refresh --
    that is why the "extracting" state exists.

    The asymmetry is the tell. The *local stop* branch of ``async_setup_entry``
    guards on exactly this condition::

        if not coordinator.data["extracting"]:

    The departure branch below it does not. Either guarding the construction, or
    hoisting the attribute defaults above the early return, closes it.
    """
    sensor = GTFSDepartureSensor(make_coordinator(extracting=True))

    assert sensor.icon, (
        "a sensor constructed while the datasource is extracting has no _icon, "
        "so reading the icon property raises AttributeError during entity "
        "addition. The assignment sits below the early return."
    )


async def test_sensor_constructed_while_extracting_has_usable_attributes(
    hass, make_coordinator
):
    """FAILS ON MAIN -- attributes come back as ``None`` rather than empty.

    The same early return is a bare ``return``, so it yields ``None``, and the
    constructor assigns that straight through::

        self._attributes = self._update_attrs()
        self._attr_extra_state_attributes = self._attributes

    ``extra_state_attributes`` is then ``None`` rather than a mapping. Every other
    exit from this method returns a dict, so ``None`` is the odd one out, and any
    consumer doing ``attrs.get(...)`` on it raises.

    Returning ``self._attributes`` -- already initialised to ``{}`` in the
    constructor -- is enough.
    """
    sensor = GTFSDepartureSensor(make_coordinator(extracting=True))

    assert sensor.extra_state_attributes is not None, (
        "extra_state_attributes is None while extracting; the early return in "
        "_update_attrs is bare, while every other exit returns a dict"
    )


async def test_unknown_origin_stop_leaves_the_sensor_unavailable(
    hass, departure_coordinator
):
    """A stop ID absent from the feed exits early without raising.

    Pins existing behaviour. This early return is one of the eleven, but unlike
    the extracting case it sits *after* the attribute defaults, so it degrades
    quietly instead of leaving the object half-built. Worth pinning precisely
    because it shows the extracting return is an outlier rather than the pattern.

    ``route_type`` must not be "2" -- the train path skips stop ID validation
    entirely, matching on name instead.
    """
    coordinator = departure_coordinator(route_type="3", origin="NO_SUCH_STOP")
    sensor = GTFSDepartureSensor(coordinator)

    assert sensor.icon, "defaults above this return should still have been applied"


# --------------------------------------------------------------------------
# Realtime attributes: the far end of the realtime pipeline
# --------------------------------------------------------------------------


async def test_realtime_attributes_are_surfaced(hass, departure_coordinator):
    """Realtime departures and delays reach the entity's attributes.

    This closes the loop on the realtime tests: ``test_realtime.py`` shows what
    ``get_rt_route_trip_statuses`` computes, and this shows what a user actually
    sees. Both singular and plural forms are published -- ``next_departure_realtime``
    for the first and ``next_departures_realtime`` for the list -- because
    templates commonly want one or the other.
    """
    # The incoming keys are human-readable strings with spaces -- "Next Services
    # RT" -- while the published ones are snake_case. The rename happens here and
    # nowhere else, so it is worth pinning both sides.
    rt = {
        ATTR_RT_UPDATED_AT: "2026-07-27T18:00:00+00:00",
        ATTR_NEXT_RT: ["2026-07-27T18:05:00+00:00", "2026-07-27T18:35:00+00:00"],
        ATTR_NEXT_RT_DELAYS: [120, 300],
    }
    coordinator = departure_coordinator(next_departure_realtime_attr=rt)
    attrs = GTFSDepartureSensor(coordinator).extra_state_attributes

    assert attrs["gtfs_rt_updated_at"] == "2026-07-27T18:00:00+00:00"
    assert attrs["next_departure_realtime"] == "2026-07-27T18:05:00+00:00"
    assert attrs["next_departures_realtime"] == rt[ATTR_NEXT_RT]
    assert attrs["next_delay_realtime"] == 120
    assert attrs["next_delays_realtime"] == [120, 300]


async def test_realtime_present_but_empty_publishes_dashes(
    hass, departure_coordinator
):
    """An RT block with no departures publishes "-" rather than omitting the keys.

    Pins existing behaviour, and it is deliberate: a template referencing
    ``next_departure_realtime`` should find *something* rather than raising once
    realtime is configured. This is the state a user lands in when the realtime
    feed is reachable but the filter dropped everything -- which, per
    ``test_realtime.py``, currently happens on a timezone mismatch.
    """
    coordinator = departure_coordinator(
        next_departure_realtime_attr={
            ATTR_RT_UPDATED_AT: "2026-07-27T18:00:00+00:00",
            ATTR_NEXT_RT: [],
            ATTR_NEXT_RT_DELAYS: [],
        }
    )
    attrs = GTFSDepartureSensor(coordinator).extra_state_attributes

    assert attrs["next_departure_realtime"] == "-"
    assert attrs["next_delay_realtime"] == "-"


async def test_no_realtime_configured_omits_realtime_keys(
    hass, departure_coordinator
):
    """Without realtime the RT attributes are absent, not "-".

    Pins the distinction between "realtime configured but empty" (dashes, above)
    and "no realtime at all" (keys absent). A dashboard can tell the two apart,
    which it could not if both rendered identically.
    """
    attrs = GTFSDepartureSensor(departure_coordinator()).extra_state_attributes

    assert "next_departure_realtime" not in attrs
    assert "gtfs_rt_updated_at" not in attrs


# --------------------------------------------------------------------------
# The local stop sensor
# --------------------------------------------------------------------------


def _local_stop(stop_id: str, departures=None) -> dict:
    return {
        "stop_id": stop_id,
        "stop_name": f"Stop {stop_id}",
        "latitude": 49.2827,
        "longitude": -123.1207,
        "departure": departures if departures is not None else ["08:00:00"],
    }


async def test_local_stop_sensor_publishes_its_own_departures(
    hass, make_coordinator
):
    """Baseline: a local stop sensor renders its stop's departures.

    Pins existing behaviour. The state is a human string rather than a timestamp
    here -- ``"Stop A (18:04)"`` -- unlike the departure sensor, which is a
    TIMESTAMP device class.
    """
    stop = _local_stop("STOP_A", ["08:00:00", "08:30:00"])
    coordinator = make_coordinator(local_stops_next_departures=[stop])
    sensor = GTFSLocalStopSensor(stop, coordinator, "Local")

    assert sensor.name == "STOP_A_local_stop_device_tracker.phone"
    assert sensor.native_value.startswith("Stop STOP_A (")
    attrs = sensor.extra_state_attributes
    assert attrs["next_departures_lines"] == ["08:00:00", "08:30:00"]
    assert attrs["latitude"] == pytest.approx(49.2827)


async def test_local_stop_sensor_claims_a_shorter_stop_ids_departures(
    hass, make_coordinator
):
    """FAILS ON MAIN -- stop "1" hijacks the sensor for stop "10".

    The sensor picks its departures out of the shared list with::

        if self._name.startswith(stop["stop_id"]):

    where ``_name`` is ``stop_id + "_local_stop_" + device_tracker_id``. That is a
    prefix test against a *concatenated* string, so the sensor for stop "10" --
    named ``10_local_stop_device_tracker.phone`` -- also matches any stop whose ID
    is a prefix of its own: "1" here.

    The loop has no break, so the last match wins and the sensor silently
    publishes another stop's departures, coordinates included. Numeric stop IDs
    are near-universal in real feeds, and short ones are common, so a feed
    containing both "1" and "10" is unremarkable.

    This is the same defect as the realtime route matcher in
    ``test_realtime.py::test_route_id_is_matched_by_substring``: a prefix or
    substring test standing in for equality on an identifier. Comparing
    ``stop["stop_id"] == self._stop["stop_id"]`` is exact and simpler than the
    string it replaces.
    """
    mine = _local_stop("10", ["10:00:00"])
    shorter = _local_stop("1", ["01:00:00"])
    # "1" second, so the unguarded loop overwrites the correct match with it.
    coordinator = make_coordinator(local_stops_next_departures=[mine, shorter])
    sensor = GTFSLocalStopSensor(mine, coordinator, "Local")

    assert sensor.extra_state_attributes["next_departures_lines"] == ["10:00:00"], (
        "the sensor for stop '10' published stop '1' departures. The match is "
        "self._name.startswith(stop['stop_id']) against a name built by "
        "concatenation, so any stop ID that prefixes this one also matches."
    )


async def test_local_stop_sensor_while_extracting_has_usable_attributes(
    hass, make_coordinator
):
    """FAILS ON MAIN -- the same bare return as the departure sensor.

    ``GTFSLocalStopSensor._update_attrs`` carries an identical early return, with
    the same consequence: ``extra_state_attributes`` becomes ``None``.

    Unlike the departure sensor this one is guarded at the call site -- the local
    stop branch of ``async_setup_entry`` checks ``extracting`` before constructing
    anything -- so it is not reachable during setup today. It is still reachable
    on a *refresh* that begins while a new datasource is extracting, since
    ``_handle_coordinator_update`` calls the same method with no such guard.
    """
    stop = _local_stop("STOP_A")
    sensor = GTFSLocalStopSensor(
        stop, make_coordinator(extracting=True, local_stops_next_departures=[stop]),
        "Local",
    )

    assert sensor.extra_state_attributes is not None, (
        "extra_state_attributes is None while extracting"
    )


async def test_local_stop_sensor_without_departures_is_quiet(hass, make_coordinator):
    """No departures yields an empty mapping, not a missing key.

    Pins existing behaviour. Overnight this is the normal state for most stops, so
    it has to be the quiet path.
    """
    stop = _local_stop("STOP_A")
    coordinator = make_coordinator(local_stops_next_departures=None)
    sensor = GTFSLocalStopSensor(stop, coordinator, "Local")

    assert sensor.extra_state_attributes["next_departures_lines"] == {}


async def test_icon_follows_the_route_type(hass, make_schedule, make_data, make_coordinator):
    """The icon is chosen from the route's type, not a fixed default.

    Pins behaviour nothing else could see. ``ICON`` is ``mdi:train`` and
    ``ICONS[2]`` is *also* ``mdi:train``, so every existing test -- which all use
    ``route_type="2"`` -- would pass with the lookup replaced by the bare
    default. Replacing ``ICONS.get(self._route.route_type, ICON)`` with ``ICON``
    left the whole suite green.

    A bus route is the cheapest way to tell the two apart, and it is worth
    telling apart: on a mixed feed the icon is how a user distinguishes a bus
    departure from a train at a glance.
    """
    from custom_components.gtfs2.const import ICON, ICONS

    assert ICONS[2] == ICON, (
        "this test assumes rail's icon equals the default, which is why a "
        "non-rail route_type is needed; that assumption no longer holds"
    )

    every_day = CalendarEntry(
        service_id="S1", monday=1, tuesday=1, wednesday=1, thursday=1,
        friday=1, saturday=1, sunday=1,
    )
    schedule, name = make_schedule(
        routes=[Route(route_type=3)],  # bus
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
    # route_type 2 matches stops by name with a LIKE; every other type matches
    # by stop_id, so the bus feed needs IDs here.
    departure = get_next_departure(
        hass,
        make_data(schedule, name, route_type="3",
                  origin="STOP_A", destination="STOP_B"),
    )
    assert departure, "precondition: the bus feed should yield a departure"

    sensor = GTFSDepartureSensor(
        make_coordinator(schedule=schedule, next_departure=departure,
                         route_type="3", origin="STOP_A", destination="STOP_B")
    )
    assert sensor.icon == ICONS[3] == "mdi:bus", (
        f"a route_type 3 (bus) service should use {ICONS[3]!r}, got "
        f"{sensor.icon!r}. The icon is being taken from the default rather than "
        "the route type."
    )

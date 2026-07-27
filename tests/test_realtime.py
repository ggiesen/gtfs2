"""GTFS-Realtime: fetch, parse, and the departure filter.

``gtfs_rt_helper.py`` is 356 statements and was at 10% coverage. It is also where
the largest share of open issues sit, and the hardest area to verify by hand --
reproducing a delayed bus, a cancelled trip, or a trip crossing midnight means
holding an agency's API credentials and waiting for that agency to produce the
situation.

Every test here builds the protobuf it needs. No credentials, no network, no
waiting. Two mechanisms make that possible:

* ``tests/fixtures/gtfs_rt.py`` serialises ``FeedMessage`` objects to wire format.
* ``get_gtfs_feed_entities`` already mounts a local adapter for ``file://`` URLs,
  so the whole fetch-parse path runs against a file on disk.

Tests marked FAILS ON MAIN are reproductions of reported behaviour, not
regressions.
"""

from __future__ import annotations

import datetime
import os
import time

import homeassistant.util.dt as dt_util
import pytest

from custom_components.gtfs2.gtfs_rt_helper import (
    convert_gtfs_realtime_alerts_to_json,
    convert_gtfs_realtime_positions_to_json,
    convert_gtfs_realtime_to_json,
    due_in_minutes,
    get_gtfs_feed_entities,
    get_rt_route_trip_statuses,
)

from .fixtures.gtfs_rt import (
    StopTimeUpdate,
    TripUpdate,
    VehiclePosition,
    build_alerts,
    build_trip_updates,
    build_vehicle_positions,
    write_feed,
)


class _RtStub:
    """The attribute surface ``get_rt_route_trip_statuses`` reads off ``self``.

    The real caller is a coordinator, but the function only ever reads these
    attributes and writes ``self.info``. Stubbing them keeps the realtime tests
    independent of coordinator construction, which needs a config entry and a
    static feed on disk.
    """

    def __init__(self, url, **overrides):
        self._trip_update_url = url
        self._vehicle_position_url = None
        self._headers = None
        self._route_delimiter = None
        self._route_id = "R1"
        self._trip_id = "T1"
        self._direction = "0"
        self._stop_id = "STOP_A"
        self._stop_sequence = 1
        self._trip_short_name = None
        self._rt_group = "route"
        self.info = {}
        for key, value in overrides.items():
            setattr(self, f"_{key}", value)


@pytest.fixture
def rt_feed(tmp_path):
    """Write a protobuf payload to disk and return its ``file://`` URL."""
    counter = {"n": 0}

    def _write(payload: bytes) -> str:
        counter["n"] += 1
        return write_feed(tmp_path / f"feed-{counter['n']}.pb", payload)

    return _write


# --------------------------------------------------------------------------
# Fetch and parse
# --------------------------------------------------------------------------


async def test_trip_data_feed_parses_to_dicts(rt_feed):
    """Baseline: a well-formed trip update feed comes back as usable entities.

    Pins existing behaviour. If this breaks, every other realtime test becomes
    uninterpretable.
    """
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    stop_time_updates=[
                        StopTimeUpdate("STOP_A", departure_delay=60, departure_time=1_800_000_000)
                    ],
                )
            ]
        )
    )
    entities = get_gtfs_feed_entities(url=url, headers=None, label="trip_data")

    assert entities, "a valid trip_data feed produced no entities"
    assert entities[0]["trip_update"]["trip"]["trip_id"] == "T1"
    assert entities[0]["trip_update"]["trip"]["route_id"] == "R1"
    stop = entities[0]["trip_update"]["stop_time_update"][0]
    assert stop["stop_id"] == "STOP_A"
    assert stop["departure"]["delay"] == 60


async def test_return_type_depends_on_the_label(rt_feed):
    """``trip_data`` yields dicts; any other label yields protobuf objects.

    Pins existing behaviour, and documents a trap. ``get_gtfs_feed_entities``
    branches on ``label``: ``trip_data`` and ``vehicle_positions`` are converted to
    JSON dicts, while every other label falls through to ``feed.ParseFromString``
    and returns ``feed.entity`` -- protobuf messages, accessed by attribute rather
    than by key.

    So the return type of one function depends on a string argument. A caller that
    passes a new label and then subscripts the result gets ``TypeError``, and a
    caller that passes ``trip_data`` and uses attribute access gets ``AttributeError``.
    Worth knowing before adding a third consumer.
    """
    payload = build_trip_updates([TripUpdate(trip_id="T1", route_id="R1")])

    as_dicts = get_gtfs_feed_entities(url=rt_feed(payload), headers=None, label="trip_data")
    as_protobuf = get_gtfs_feed_entities(url=rt_feed(payload), headers=None, label="alerts")

    assert isinstance(as_dicts[0], dict)
    assert as_dicts[0]["trip_update"]["trip"]["trip_id"] == "T1"

    assert not isinstance(as_protobuf[0], dict)
    assert as_protobuf[0].trip_update.trip.trip_id == "T1"


async def test_empty_feed_yields_no_entities(rt_feed):
    """A feed with a valid header and no entities is not an error.

    Agencies publish empty feeds routinely -- overnight, or when nothing is
    running. This must be quiet, because the caller treats falsy as "no realtime"
    and falls back to the static schedule.
    """
    entities = get_gtfs_feed_entities(
        url=rt_feed(build_trip_updates([])), headers=None, label="trip_data"
    )
    assert not entities


async def test_http_error_returns_none(rt_feed):
    """A non-200 response yields ``None`` rather than raising.

    Pins existing behaviour. Relevant to the authentication reports (#158, #122,
    #109): a rejected key gives 401 or 403, and the integration has to survive that
    without taking the sensor down with a traceback.
    """
    import responses as responses_mod

    for status in (401, 403, 404, 500, 502):
        with responses_mod.RequestsMock() as mock:
            mock.add(
                responses_mod.GET,
                "https://transit.example/rt",
                body="denied",
                status=status,
            )
            result = get_gtfs_feed_entities(
                url="https://transit.example/rt", headers=None, label="trip_data"
            )
        assert result is None, f"status {status} should yield None, got {result!r}"


async def test_headers_are_forwarded(rt_feed):
    """API keys reach the server.

    Several open issues are authentication failures where the reporter cannot tell
    whether the key was wrong or never sent. This pins that headers configured on
    the entry are actually attached to the request, so that question is settled
    once instead of per-report.
    """
    import responses as responses_mod

    payload = build_trip_updates([TripUpdate(trip_id="T1", route_id="R1")])
    with responses_mod.RequestsMock() as mock:
        mock.add(
            responses_mod.GET, "https://transit.example/rt", body=payload, status=200
        )
        get_gtfs_feed_entities(
            url="https://transit.example/rt",
            headers={"x-api-key": "sekrit"},
            label="trip_data",
        )
        assert mock.calls[0].request.headers["x-api-key"] == "sekrit"


async def test_body_substring_check_rejects_a_valid_feed(rt_feed):
    """FAILS ON MAIN -- a legitimate feed is discarded for containing "Not Found".

    The success test is a substring search of the response *body*::

        if response.status_code == 200 and "Bad Gateway" not in response.text \\
           and "Not Found" not in response.text:

    For a protobuf response ``response.text`` is a best-effort character decode of
    binary data, and the check runs against that. Any feed whose bytes happen to
    decode to a string containing "Not Found" is thrown away with a logged error,
    even though it parsed fine and the status was 200.

    That is not hypothetical here: a stop name, a route name, or an alert body is
    free text supplied by the agency. A service alert reading "Station Not Found"
    is enough. The feed is dropped, all realtime disappears, and the log blames the
    upstream server.

    Checking ``status_code`` alone is sufficient -- the parse step already rejects
    anything that is not a feed. If HTML error pages served with a 200 really need
    catching, the test belongs on the content type, not on a substring of the body.
    """
    url = rt_feed(
        build_alerts([("Elevator out of service", "Platform 3 Not Found on map")])
    )
    entities = get_gtfs_feed_entities(url=url, headers=None, label="alerts")

    assert entities, (
        "a valid alerts feed was rejected because the alert text contains the "
        'substring "Not Found". The success check searches the decoded response '
        "body for upstream error strings, so agency-supplied free text can veto "
        "the whole feed."
    )


# --------------------------------------------------------------------------
# due_in_minutes, and the timezone skew it inherits
# --------------------------------------------------------------------------


async def test_due_in_minutes_requires_a_naive_local_datetime(hass):
    """``due_in_minutes`` compares naive datetimes against HA's local clock.

    Pins the contract::

        diff = timestamp - dt_util.now().replace(tzinfo=None)

    The right-hand side is HA's configured local time with the tzinfo stripped. So
    the argument must be naive *and already in HA's timezone*. Passing an aware
    datetime raises; passing a naive UTC datetime silently skews by the offset,
    which is the subject of the next test.
    """
    now_local_naive = dt_util.now().replace(tzinfo=None)

    # Both offsets overshoot the minute boundary by half a minute on purpose.
    # ``int()`` truncates toward zero, so an exact 600 second offset lands on 9 as
    # soon as any wall-clock time passes between these two lines -- which it does.
    assert due_in_minutes(now_local_naive + datetime.timedelta(seconds=630)) == 10
    assert due_in_minutes(now_local_naive - datetime.timedelta(seconds=630)) == -10

    # Truncation toward zero, not rounding, and therefore asymmetric about zero:
    # a departure 59 seconds away reads as 0 minutes, and one 59 seconds late also
    # reads as 0. The dead zone either side of zero is a full two minutes wide,
    # which is worth knowing given that the realtime filter's threshold is
    # exactly ``>= 0``.
    assert due_in_minutes(now_local_naive + datetime.timedelta(seconds=59)) == 0
    assert due_in_minutes(now_local_naive - datetime.timedelta(seconds=59)) == 0

    with pytest.raises(TypeError):
        due_in_minutes(dt_util.now())


@pytest.fixture
def process_timezone():
    """Temporarily move the *process* timezone, leaving HA's configuration alone.

    ``datetime.fromtimestamp`` reads the OS timezone, while ``dt_util.now()`` reads
    Home Assistant's configured one. Being able to set them independently is what
    makes the skew below demonstrable rather than dependent on where the suite runs.
    """
    previous = os.environ.get("TZ")

    def _set(zone: str):
        os.environ["TZ"] = zone
        time.tzset()

    yield _set

    if previous is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = previous
    time.tzset()


def _feed_with_departure_at(rt_feed, stop_time: int, *, delay: int = 0) -> str:
    return rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    stop_time_updates=[
                        StopTimeUpdate(
                            "STOP_A",
                            departure_delay=delay,
                            departure_time=stop_time,
                            arrival_time=stop_time,
                        )
                    ],
                )
            ]
        )
    )


async def test_departure_filter_drops_imminent_departures_when_process_tz_is_behind(
    hass, rt_feed, process_timezone
):
    """FAILS ON MAIN -- the filter and the stored value use different clocks.

    Three lines apart, the same timestamp is converted two different ways::

        if due_in_minutes(datetime.fromtimestamp(stop_time)) >= 0:        # line 279
            ...append(datetime.utcfromtimestamp(stop_time).replace(tzinfo=UTC))  # 282

    ``utcfromtimestamp`` plus a UTC tag is correct: the stored departure is the
    right instant. ``fromtimestamp`` is not -- it converts using the *process*
    timezone, and ``due_in_minutes`` then subtracts *Home Assistant's configured*
    timezone. When those two disagree, every realtime departure is judged against a
    clock shifted by the difference.

    The sign of the error follows the sign of the offset, and both directions are
    reported behaviour:

    * HA timezone **behind** the process timezone: departures that already left
      keep passing the filter, so stale times are advertised for hours.
    * HA timezone **ahead**: valid upcoming departures fail ``>= 0`` and are
      dropped. The delay is still recorded -- the append to ``delays`` sits outside
      the branch -- so the sensor reports a delay with no departure time behind it,
      which matches #157.

    Reachability depends on deployment: the two clocks agree when the container's
    TZ is set to the same zone as HA's configuration, and disagree when it is not,
    which is the default in a plain container where the process stays on UTC. This
    test forces the disagreement so the mechanism is unambiguous rather than
    dependent on the runner's environment.

    The fix is a one-word change: ``utcfromtimestamp`` on line 279 to match line
    282, comparing against ``dt_util.utcnow()``.
    """
    # HA is on Toronto, UTC-4 in July (conftest pins it). Putting the process on
    # Honolulu, UTC-10, makes fromtimestamp read six hours behind HA's naive now,
    # so anything less than six hours out is judged to be in the past.
    process_timezone("Pacific/Honolulu")

    # A departure two minutes from now, as a real POSIX instant.
    stop_time = int(dt_util.utcnow().timestamp()) + 120
    result = get_rt_route_trip_statuses(
        _RtStub(_feed_with_departure_at(rt_feed, stop_time, delay=300))
    )

    stop = result.get("R1", {}).get("0", {}).get("STOP_A", {})
    assert stop.get("delays") == [300], (
        "precondition: the stop should have matched and recorded its delay"
    )
    assert stop.get("departures"), (
        "a departure two minutes away was dropped by the 'ignore times in the "
        "past' filter. The filter converts the timestamp with "
        "datetime.fromtimestamp (process timezone) but compares against "
        "dt_util.now() (Home Assistant's timezone). The delay was still recorded, "
        "so the sensor reports a delay with no time behind it (issue #157)."
    )


async def test_departure_filter_retains_stale_departures_when_process_tz_is_ahead(
    hass, rt_feed, process_timezone
):
    """FAILS ON MAIN -- the same skew, the other direction, in the default setup.

    The mirror image of the test above. When the process timezone is *ahead* of
    Home Assistant's, departures that have already happened keep passing the
    "ignore arrival times in the past" filter, and stale times are advertised as
    upcoming for as long as the offset.

    This direction matters more than the first, because it needs no unusual
    configuration to reach. A container left on UTC -- the default -- with Home
    Assistant configured for any timezone in the Americas produces it directly:
    Toronto gives four or five hours of stale departures, Vancouver seven or eight.

    That is a good match for the ETA complaints in #163, which is a Vancouver
    (TransLink) report. It also explains why the problem is so hard to characterise
    from the outside: the size of the error equals the UTC offset, so it looks like
    a different bug in every timezone, and none at all for users on UTC.

    This test writes no TZ of its own -- the runner pins ``TZ=UTC`` and conftest
    pins Home Assistant to Toronto, which is already the failing combination.
    Setting it explicitly keeps the test honest if either default changes.
    """
    process_timezone("UTC")

    stop_time = int(dt_util.utcnow().timestamp()) - 3600  # an hour ago
    result = get_rt_route_trip_statuses(
        _RtStub(_feed_with_departure_at(rt_feed, stop_time))
    )

    stop = result.get("R1", {}).get("0", {}).get("STOP_A", {})
    assert not stop.get("departures"), (
        "a departure an hour in the past is still being advertised as upcoming. "
        "The filter converts with datetime.fromtimestamp (process TZ, here UTC) "
        "and compares against dt_util.now() (Home Assistant's TZ, here Toronto), "
        f"so it is wrong by the UTC offset. Retained: {stop.get('departures')}"
    )


async def test_departure_filter_is_correct_when_both_clocks_agree(
    hass, rt_feed, process_timezone
):
    """Control: with the process on HA's timezone, the filter behaves.

    This is what pins the diagnosis. The same two feeds -- one departure imminent,
    one an hour past -- are classified correctly as soon as the two clocks agree,
    which rules out the feed builder, the matcher and the fixture as causes and
    leaves only the timezone conversion.

    It also guards the fix: a change that simply deleted the comparison would make
    the two failing tests above pass while breaking this one.
    """
    process_timezone("America/Toronto")  # matches conftest's DEFAULT_TZ
    now = int(dt_util.utcnow().timestamp())

    upcoming = get_rt_route_trip_statuses(
        _RtStub(_feed_with_departure_at(rt_feed, now + 900))
    )
    assert upcoming["R1"]["0"]["STOP_A"]["departures"], (
        "a departure 15 minutes out should be kept when the clocks agree"
    )

    past = get_rt_route_trip_statuses(
        _RtStub(_feed_with_departure_at(rt_feed, now - 3600))
    )
    assert not past["R1"]["0"]["STOP_A"]["departures"], (
        "a departure an hour ago should be dropped when the clocks agree"
    )


# --------------------------------------------------------------------------
# Entity matching
# --------------------------------------------------------------------------


async def test_matching_route_and_direction_records_the_departure(hass, rt_feed):
    """Baseline for the matcher: the right route and direction is picked up."""
    stop_time = int(dt_util.utcnow().timestamp()) + 900
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    direction_id=0,
                    stop_time_updates=[
                        StopTimeUpdate(
                            "STOP_A",
                            departure_time=stop_time,
                            arrival_time=stop_time,
                            departure_delay=120,
                        )
                    ],
                )
            ]
        )
    )
    # Keep the two clocks together so this test is about matching, not skew.
    result = get_rt_route_trip_statuses(_RtStub(url))

    assert "R1" in result
    assert result["R1"]["0"]["STOP_A"]["delays"] == [120]


async def test_route_id_is_matched_by_substring(hass, rt_feed):
    """FAILS ON MAIN -- route "1" collects realtime belonging to route "100".

    The matcher accepts a route when::

        route_id == self._route_id or self._route_id in route_id

    That second clause is a substring test. It exists for SIRI feeds, where the
    feed's route identifier carries a prefix and never compares equal -- a real
    need, noted in the comment above the condition. But it does not check for a
    delimiter, so it also fires on any route whose ID merely *contains* the
    configured one.

    Numeric route IDs are near-universal, and short ones are common: a user
    tracking route "1" silently inherits realtime from "10", "100", "21" and
    "N1". The same clause exists for ``trip_id``. The symptom is realtime that
    looks plausible but belongs to a different service, which is close to
    undiagnosable from a bug report -- and it gets worse as an agency adds routes,
    so a working configuration breaks on a feed update with no local change.

    A delimiter-aware match -- equality, or a match up to a separator -- keeps the
    SIRI case working without swallowing unrelated routes.
    """
    stop_time = int(dt_util.utcnow().timestamp()) + 900
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T100",
                    route_id="100",  # a different route that contains "1"
                    direction_id=0,
                    stop_time_updates=[
                        StopTimeUpdate(
                            "STOP_A",
                            departure_time=stop_time,
                            arrival_time=stop_time,
                            departure_delay=999,
                        )
                    ],
                )
            ]
        )
    )
    result = get_rt_route_trip_statuses(_RtStub(url, route_id="1", trip_id="T1"))

    assert not result.get("1"), (
        "route '1' picked up realtime published for route '100' because the "
        "matcher falls back to a substring test. The 999 second delay shown "
        "belongs to a different service."
    )


async def test_stop_sequence_matches_when_stop_id_is_absent(hass, rt_feed):
    """A feed giving only ``stop_sequence`` still matches, by position.

    Pins existing behaviour and its documented best-guess: when ``stop_id`` is
    empty the code assumes the sequence number identifies the configured stop.
    Some agencies omit stop IDs entirely, so without this nothing would match.
    """
    stop_time = int(dt_util.utcnow().timestamp()) + 600
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    stop_time_updates=[
                        StopTimeUpdate(
                            "",  # no stop_id
                            stop_sequence=4,
                            departure_time=stop_time,
                            arrival_time=stop_time,
                            departure_delay=45,
                        )
                    ],
                )
            ]
        )
    )
    result = get_rt_route_trip_statuses(_RtStub(url, stop_sequence=4))

    assert result.get("R1", {}).get("0", {}).get("STOP_A", {}).get("delays") == [45], (
        "a stop_time_update with no stop_id but a matching stop_sequence should "
        "be attributed to the configured stop"
    )


async def test_larger_delay_of_arrival_and_departure_wins(hass, rt_feed):
    """The reported delay is the greater of arrival and departure.

    Pins existing behaviour. Feeds disagree about which field carries the useful
    number, and some populate only one, so the code takes the larger. Worth
    pinning because it is a deliberate choice that reads like an accident.
    """
    stop_time = int(dt_util.utcnow().timestamp()) + 600
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    stop_time_updates=[
                        StopTimeUpdate(
                            "STOP_A",
                            arrival_delay=600,
                            departure_delay=120,
                            arrival_time=stop_time,
                            departure_time=stop_time,
                        )
                    ],
                )
            ]
        )
    )
    result = get_rt_route_trip_statuses(_RtStub(url))
    assert result["R1"]["0"]["STOP_A"]["delays"] == [600]


async def test_missing_arrival_time_falls_back_to_departure_time(hass, rt_feed):
    """``arrival.time == 0`` means absent, so departure time is used.

    Pins existing behaviour. protobuf scalar fields default to 0 rather than
    being absent, so 0 is the only available "unset" signal -- which is also why a
    genuine timestamp of 0 (1970) could not be distinguished. Harmless in
    practice, but it is the reason the check reads as it does.
    """
    stop_time = int(dt_util.utcnow().timestamp()) + 600
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    stop_time_updates=[
                        StopTimeUpdate(
                            "STOP_A", departure_time=stop_time, departure_delay=30
                        )
                    ],
                )
            ]
        )
    )
    result = get_rt_route_trip_statuses(_RtStub(url))
    departures = result["R1"]["0"]["STOP_A"]["departures"]
    assert len(departures) == 1
    assert departures[0] == datetime.datetime.fromtimestamp(
        stop_time, tz=datetime.timezone.utc
    )


async def test_departures_are_sorted(hass, rt_feed):
    """Multiple updates for one stop come back in time order.

    Pins existing behaviour. The sort loop indexes ``departure_times[self._route_id]``
    while iterating ``for route in departure_times``, which is only correct because
    the dict never holds more than the one configured route. It works today; it
    would stop working the moment a second route key were added.
    """
    base = int(dt_util.utcnow().timestamp()) + 600
    url = rt_feed(
        build_trip_updates(
            [
                TripUpdate(
                    trip_id="T1",
                    route_id="R1",
                    stop_time_updates=[
                        StopTimeUpdate(
                            "STOP_A", stop_sequence=1,
                            arrival_time=base + 1800, departure_time=base + 1800,
                        ),
                        StopTimeUpdate(
                            "STOP_A", stop_sequence=2,
                            arrival_time=base, departure_time=base,
                        ),
                    ],
                )
            ]
        )
    )
    departures = get_rt_route_trip_statuses(_RtStub(url))["R1"]["0"]["STOP_A"][
        "departures"
    ]
    assert departures == sorted(departures)


# --------------------------------------------------------------------------
# The JSON converters
# --------------------------------------------------------------------------


async def test_trip_update_converter_shape():
    """``convert_gtfs_realtime_to_json`` produces the keys its consumer indexes.

    The consumer reaches into ``entity["trip_update"]["trip"]["route_id"]`` and
    ``stop["arrival"]["delay"]`` with no ``.get`` guards, so the converter's output
    shape is effectively a contract. This pins it.
    """
    payload = build_trip_updates(
        [
            TripUpdate(
                trip_id="T1",
                route_id="R1",
                direction_id=1,
                start_time="08:00:00",
                start_date="20260727",
                stop_time_updates=[
                    StopTimeUpdate(
                        "STOP_A", stop_sequence=3, arrival_delay=60, arrival_time=1_800_000_000
                    )
                ],
            )
        ],
        timestamp=1_800_000_000,
    )
    result = convert_gtfs_realtime_to_json(payload)

    assert result["header"]["gtfs_realtime_version"] == "2.0"
    assert result["header"]["timestamp"] == 1_800_000_000
    trip = result["entity"][0]["trip_update"]["trip"]
    assert trip == {
        "trip_id": "T1",
        "start_time": "08:00:00",
        "start_date": "20260727",
        "route_id": "R1",
        # Stringified by the converter; the matcher compares it with str() on both
        # sides, so this has to stay a string.
        "direction_id": "1",
    }
    stop = result["entity"][0]["trip_update"]["stop_time_update"][0]
    assert stop["stop_sequence"] == 3
    assert stop["arrival"] == {"delay": 60, "time": 1_800_000_000}
    assert stop["departure"] == {"delay": 0, "time": 0}


async def test_vehicle_position_converter_shape():
    """Positions convert with coordinates intact."""
    payload = build_vehicle_positions(
        [
            VehiclePosition(
                trip_id="T1",
                route_id="R1",
                vehicle_id="BUS7",
                latitude=49.2827,
                longitude=-123.1207,
                bearing=180.0,
            )
        ]
    )
    result = convert_gtfs_realtime_positions_to_json(payload)
    vehicle = result["entity"][0]["vehicle"]

    assert vehicle["vehicle"]["id"] == "BUS7"
    assert vehicle["position"]["latitude"] == pytest.approx(49.2827)
    assert vehicle["position"]["longitude"] == pytest.approx(-123.1207)


async def test_alerts_converter_keeps_translations():
    """Alert text survives conversion.

    Alert bodies are the free text that the body-substring check in
    ``get_gtfs_feed_entities`` searches, which is what makes that check reachable.
    """
    payload = build_alerts([("Elevator outage", "Use the ramp at the north end")])
    result = convert_gtfs_realtime_alerts_to_json(payload)

    rendered = str(result)
    assert "Elevator outage" in rendered
    assert "ramp at the north end" in rendered


async def test_malformed_payload_is_rejected():
    """Bytes that are not a feed raise rather than yielding a half-parsed feed.

    Pins existing behaviour so a future change to error handling is a visible
    decision. This matters for the authentication reports: an HTML login page
    served with a 200 reaches the parser as bytes, and the failure has to be
    attributable.
    """
    from google.protobuf.message import DecodeError

    # A long run of high bytes: valid UTF-8 refusal and invalid protobuf.
    with pytest.raises((DecodeError, UnicodeDecodeError)):
        convert_gtfs_realtime_to_json(b"\xff\xfe\xfd" * 40)

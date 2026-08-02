"""The behaviours this suite reproduces but upstream has not fixed yet.

Every entry below is a test that **fails against main on purpose**. Each one
describes what a user expects rather than what the code currently does, and the
docstring on the test itself explains the mechanism and names the issue.

Why a registry rather than ``@pytest.mark.xfail`` on each test
--------------------------------------------------------------

Three reasons, in order of how much they matter:

1. **The test files stay readable as plain reproductions.** Someone reviewing
   ``test_realtime.py`` sees a test asserting correct behaviour, not a test
   pre-annotated with an excuse. That matters when the point of the branch is to
   show a maintainer what is broken.

2. **It is one list.** "What is known to be broken" is a question with a single
   answer, in one file, rather than something to be reconstructed by grepping for
   decorators across nine modules.

3. **Removing an entry is the natural way to record a fix.** When a bug is fixed,
   the test starts passing, ``strict=True`` turns that into a loud XPASS failure,
   and the fix is not complete until the line below is deleted. The registry
   cannot drift out of date without CI saying so.

The markers are applied in ``conftest.py`` by ``pytest_collection_modifyitems``.
They are **strict**: a listed test that unexpectedly passes fails the run. That
is the property that makes a green CI badge meaningful -- green means "everything
we expect to work does, and everything we know to be broken still is", and the
run goes red on a regression *or* on an unrecorded fix.
"""

from __future__ import annotations

#: Test node id -> short reason. Keep the reason to one line; the full
#: explanation belongs in the test's own docstring.
KNOWN_FAILURES: dict[str, str] = {
    # ---- Date handling: local time vs SQLite's UTC date('now') -------------
    "tests/test_timezone.py::test_service_today_is_found_when_utc_has_already_rolled_over": (
        "#166: date('now') is UTC, so today's service vanishes once UTC rolls over"
    ),
    "tests/test_timezone.py::test_daily_service_yields_a_future_departure_when_utc_has_rolled_over": (
        "#166: the same skew leaves only already-departed trips on offer"
    ),
    "tests/test_timezone.py::test_calendar_feed_start_and_end_dates_use_the_local_date": (
        "#166: calendar validity windows expire a day early behind UTC"
    ),
    "tests/test_calendar_and_exceptions.py::test_calendar_dates_only_feed_labels_a_next_day_departure_as_tomorrow": (
        "#164: calendar_dates-only feed with service ONLY tomorrow still lists a "
        "departure dated today and labels it day=today"
    ),
    "tests/test_calendar_and_exceptions.py::test_calendar_dates_only_feed_does_not_overwrite_todays_trip_id": (
        "#164: tomorrow's row overwrites today's at the same clock time, so "
        "today's departure carries tomorrow's trip_id"
    ),
    "tests/test_calendar_and_exceptions.py::test_calendar_dates_removal_suppresses_tomorrows_departure": (
        "unquoted date literal: SQLite reads 2026-07-28 as arithmetic (=1991), "
        "so calendar_dates removals never match and cancelled service is offered"
    ),
    # ---- Realtime ----------------------------------------------------------
    "tests/test_realtime.py::test_departure_filter_drops_imminent_departures_when_process_tz_is_behind": (
        "#157: filter uses datetime.fromtimestamp (process TZ) but compares "
        "against dt_util.now() (HA TZ); valid departures are dropped"
    ),
    "tests/test_realtime.py::test_departure_filter_retains_stale_departures_when_process_tz_is_ahead": (
        "#163: the same skew the other way; stale departures stay on offer for "
        "as long as the UTC offset"
    ),
    "tests/test_realtime.py::test_route_id_is_matched_by_substring": (
        "route '1' collects realtime published for route '100'; the SIRI "
        "fallback match is a substring test rather than delimiter-aware"
    ),
    "tests/test_realtime.py::test_body_substring_check_rejects_a_valid_feed": (
        "the success check greps the decoded body for 'Not Found', so agency "
        "free text in an alert can veto an otherwise valid feed"
    ),
    # ---- Sensor entities ---------------------------------------------------
    "tests/test_sensor.py::test_sensor_constructed_while_extracting_raises_on_icon": (
        "the extracting early return sits above 'self._icon = ICON', so the "
        "icon property raises AttributeError during entity addition"
    ),
    "tests/test_sensor.py::test_sensor_constructed_while_extracting_has_usable_attributes": (
        "the same return is bare, so extra_state_attributes is None, not a dict"
    ),
    "tests/test_sensor.py::test_local_stop_sensor_while_extracting_has_usable_attributes": (
        "same bare return in GTFSLocalStopSensor"
    ),
    "tests/test_sensor.py::test_local_stop_sensor_claims_a_shorter_stop_ids_departures": (
        "name.startswith(stop_id) against a concatenated name, so the sensor "
        "for stop '10' publishes stop '1' departures"
    ),
    # ---- Datasource download (#168) ---------------------------------------
    "tests/test_get_gtfs_download.py::test_failed_refresh_destroys_the_existing_datasource": (
        "#168: remove_datasource runs before the fetch, so a failed download "
        "leaves the datasource with neither archive nor database"
    ),
    "tests/test_get_gtfs_download.py::test_http_error_body_is_not_stored_as_the_feed": (
        "#168: no raise_for_status, so a 404 error page is stored as the feed "
        "and get_gtfs returns 'extracting', which the caller cannot tell from "
        "a real in-progress unpack"
    ),
    "tests/test_get_gtfs_download.py::test_a_200_that_is_not_a_zip_is_rejected": (
        "#168: a maintenance page served with 200 is stored as the archive; "
        "a status check alone would not catch it"
    ),
    "tests/test_get_gtfs_download.py::test_request_has_a_timeout": (
        "#168: requests.get has no timeout, so a stalled peer pins an executor "
        "thread indefinitely"
    ),
    # ---- Config flow -------------------------------------------------------
    "tests/test_config_flow.py::test_datasource_name_is_truncated_at_the_first_dot": (
        "split('.')[0] cuts at the first dot, so 'go_transit.v2' is offered as "
        "'go_transit' and no longer resolves to a real filename"
    ),
    "tests/test_config_flow.py::test_two_dotted_names_do_not_collapse_together": (
        "the same truncation collapses two distinct feeds into one menu entry"
    ),
    # ---- Schedule type contract -------------------------------------------
    "tests/test_schedule_type_contract.py::test_non_schedule_in_data_does_not_raise[no_zip_file]": (
        "get_gtfs sentinel reaches schedule.engine and raises AttributeError"
    ),
    "tests/test_schedule_type_contract.py::test_non_schedule_in_data_does_not_raise[no_data_file]": (
        "get_gtfs sentinel reaches schedule.engine and raises AttributeError"
    ),
    "tests/test_schedule_type_contract.py::test_non_schedule_in_data_does_not_raise[extracting]": (
        "get_gtfs sentinel reaches schedule.engine and raises AttributeError"
    ),
    "tests/test_schedule_type_contract.py::test_non_schedule_in_data_does_not_raise[None]": (
        "a bare return reaches schedule.engine and raises AttributeError"
    ),
}

"""The config and options flows.

``config_flow.py`` was at 0% coverage. It is the only part of the integration a
user interacts with directly, and it is where several "cannot set it up at all"
reports land -- #109 (WMATA), #151 (sensor unavailable once realtime is added),
#122 (query-string authentication).

Unlike the query and realtime tests, most of this file is driven through Home
Assistant's own flow machinery (``hass.config_entries.flow.async_init``) rather
than by calling methods directly, because the interesting failures are in how the
steps hand data to each other, not in any one step.

Tests marked FAILS ON MAIN are reproductions.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pygtfs
import pytest
from homeassistant import config_entries, data_entry_flow

from custom_components.gtfs2.const import DEFAULT_PATH, DOMAIN
from custom_components.gtfs2.gtfs_helper import get_datasources

from .fixtures.gtfs_feed import CalendarEntry, Trip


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
def default_path_dir(hass):
    """The literal ``gtfs2`` directory the flow reads, emptied afterwards.

    The flow hardcodes ``DEFAULT_PATH`` rather than taking a directory, so unlike
    the query tests these cannot use a per-test directory. The next best thing is
    to record what was there on entry and remove only what the test added, so a
    developer's real feeds are never deleted and tests still cannot see each
    other's datasources.
    """
    directory = Path(hass.config.path(DEFAULT_PATH))
    directory.mkdir(parents=True, exist_ok=True)
    preexisting = set(directory.iterdir())

    yield directory

    for path in set(directory.iterdir()) - preexisting:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


@pytest.fixture
def datasource(default_path_dir, request):
    """Build a loaded ``.sqlite`` datasource where the flow will find it."""
    from .fixtures.gtfs_feed import build_feed

    def _make(stem: str | None = None, **feed_kwargs) -> str:
        stem = stem or "flow_%s" % request.node.name[:40].replace("[", "_").replace(
            "]", "_"
        )
        zip_path = default_path_dir / f"{stem}.zip"
        db_path = default_path_dir / f"{stem}.sqlite"
        feed_kwargs.setdefault("calendar", [_every_day()])
        feed_kwargs.setdefault(
            "trips",
            [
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
        build_feed(zip_path, **feed_kwargs)
        schedule = pygtfs.Schedule(str(db_path))
        pygtfs.append_feed(schedule, str(zip_path))
        schedule.session.close()
        schedule.engine.dispose()
        return stem

    return _make


# --------------------------------------------------------------------------
# Datasource discovery
# --------------------------------------------------------------------------


async def test_datasources_lists_loaded_feeds(hass, datasource):
    """Baseline: a ``.sqlite`` in the data directory is offered to the user.

    Pins existing behaviour. Everything else in the flow depends on this, and
    "my feed does not appear in the dropdown" is a recurring support question.
    """
    stem = datasource()
    assert stem in await get_datasources(hass, DEFAULT_PATH)


async def test_datasource_name_is_truncated_at_the_first_dot(
    hass, default_path_dir, datasource
):
    """FAILS ON MAIN -- a datasource whose name contains a dot is unusable.

    Discovery derives the name a user picks from the filename with::

        if file.endswith(".sqlite"):
            datasources.append(file.split(".")[0])

    ``split(".")[0]`` cuts at the *first* dot, not the last, so
    ``go_transit.v2.sqlite`` is offered as ``go_transit``. That truncated string is
    what gets stored in the config entry, and every later lookup rebuilds the
    filename as ``<name>.sqlite`` -- which does not exist. The entry is created and
    then fails to load.

    Two ways in, neither exotic. A user naming a feed after a version or a date
    (``go_transit.2026-07``) hits it directly. Worse, two such feeds collapse to
    the same menu label, so the dropdown shows what looks like a duplicate and
    neither choice resolves.

    ``removesuffix(".sqlite")`` -- or ``os.path.splitext``, which cuts at the last
    dot -- is exact and no longer.
    """
    stem = datasource("go_transit.v2")
    assert (default_path_dir / f"{stem}.sqlite").exists(), "precondition"

    datasources = await get_datasources(hass, DEFAULT_PATH)

    assert "go_transit.v2" in datasources, (
        f"the datasource was offered as {datasources!r}. The name is derived with "
        'split(".")[0], which cuts at the first dot, so the stored value does not '
        "round-trip back to a filename that exists."
    )


async def test_two_dotted_names_do_not_collapse_together(hass, datasource):
    """FAILS ON MAIN -- distinct feeds present as one menu entry.

    The sharper consequence of the truncation above: ``metro.a`` and ``metro.b``
    are two separate, valid datasources that both render as ``metro``. The user
    sees a duplicated dropdown entry and cannot select either one.
    """
    datasource("metro.a")
    datasource("metro.b")

    datasources = await get_datasources(hass, DEFAULT_PATH)

    assert len(set(datasources)) == len(datasources), (
        f"two distinct datasources collapsed to the same name: {datasources!r}"
    )


# --------------------------------------------------------------------------
# Flow structure
# --------------------------------------------------------------------------


async def test_user_step_offers_the_four_entry_points(hass):
    """The opening menu lists the four ways in.

    Pins existing behaviour. Each option is a separately-implemented branch, so
    this is the cheapest guard against one being dropped by a refactor.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    assert result["type"] == data_entry_flow.FlowResultType.MENU
    assert set(result["menu_options"]) == {
        "start_end",
        "local_stops",
        "source",
        "remove",
    }


async def test_start_end_offers_the_available_datasources(hass, datasource):
    """Choosing "start_end" presents a form listing loaded feeds.

    Pins existing behaviour and the wiring between discovery and the form.
    """
    stem = datasource()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "start_end"}
    )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "start_end"
    assert stem in str(result["data_schema"])


async def test_config_entry_version_is_pinned(hass):
    """``VERSION`` is a migration contract, not an incidental number.

    Pins it deliberately. Home Assistant calls ``async_migrate_entry`` for entries
    written by an older version, so bumping this without adding the corresponding
    migration silently strands existing users' entries. A test that fails on the
    bump is a prompt to write the migration.
    """
    from custom_components.gtfs2.config_flow import ConfigFlow

    assert ConfigFlow.VERSION == 10, (
        "the config entry version changed; add the matching migration in "
        "async_migrate_entry and update this test"
    )


async def test_local_stops_creates_an_entry(hass, datasource):
    """The shortest complete path: pick a feed and a tracker, get an entry.

    Pins the one branch of the flow that terminates without needing agency, route
    and stop selection, so it is the cleanest end-to-end check that a config entry
    is actually written with the fields the coordinator later reads.
    """
    stem = datasource()
    hass.states.async_set("person.tester", "home", {"latitude": 0, "longitude": 0})

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "local_stops"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "file": stem,
            "device_tracker_id": "person.tester",
            "name": "My Local Stops",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY, (
        f"expected an entry, got {result['type']} ({result.get('reason')})"
    )
    assert result["title"] == "My Local Stops"
    data = result["data"]
    assert data["file"] == stem
    assert data["device_tracker_id"] == "person.tester"
    # Set by the step rather than the user; the coordinator reads both.
    assert data["url"] == "na"
    assert data["extract_from"] == "zip"


async def test_start_end_walks_through_to_an_entry(hass, datasource):
    """The full start/end path: feed, agency, route type, route, stops.

    Pins the long path end to end. Each step feeds ``self._user_inputs``, which is
    accumulated across steps and written wholesale at the end, so a step that
    forgets to update it loses data silently. Walking the whole flow is the only
    way that shows up.
    """
    stem = datasource()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "start_end"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"file": stem}
    )

    # From here the steps are data-dependent; walk them by step_id rather than
    # assuming an order, so the test describes the path instead of hardcoding it.
    answers = {
        "agency": {"agency": "Test Transit"},
        "route_type": {"route_type": "2"},
        "route": {"route": "R1: 1 (Test Route)"},
        "stops": {
            "origin": "STOP_A: Origin",
            "destination": "STOP_B: Destination",
            "name": "A to B",
        },
        # The train path takes free-text stop *names*, matched with a LIKE,
        # because train feeds routinely make stop IDs unselectable. Passing the
        # "ID: Name" form the other steps use aborts with "stop_incorrect".
        "stops_train": {
            "origin": "Origin",
            "destination": "Destination",
            "name": "A to B",
            "include_tomorrow": False,
        },
    }
    seen = []
    while result["type"] == data_entry_flow.FlowResultType.FORM:
        step = result["step_id"]
        seen.append(step)
        assert step in answers, (
            f"flow reached unexpected step {step!r} after {seen!r}; "
            f"schema was {result['data_schema']}"
        )
        assert len(seen) < 10, f"flow did not terminate: {seen!r}"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], answers[step]
        )

    await hass.async_block_till_done()
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY, (
        f"walked {seen!r} and got {result['type']} ({result.get('reason')})"
    )
    assert result["data"]["file"] == stem


# --------------------------------------------------------------------------
# Options flow
# --------------------------------------------------------------------------


async def test_options_flow_without_realtime_saves_directly(hass, datasource):
    """Options without realtime terminate at the first step.

    Pins the branch. The realtime toggle decides whether the flow ends here or
    continues to a second form, and #151 is a report of the sensor breaking once
    realtime is turned on, so which branch runs matters.
    """
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    stem = datasource()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "file": stem,
            "url": "na",
            "extract_from": "zip",
            "origin": "STOP_A: Origin",
            "destination": "STOP_B: Destination",
            "name": "A to B",
            "route": "R1: 1 (Test Route)",
        },
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"refresh_interval": 20, "offset": 5, "real_time": False}
    )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"]["refresh_interval"] == 20
    assert result["data"]["offset"] == 5


async def test_options_flow_with_realtime_asks_for_urls(hass, datasource):
    """Enabling realtime advances to the realtime form rather than saving.

    Pins the second branch, and the point at which a user supplies the trip
    update URL and API key -- the settings behind the authentication reports.
    """
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    stem = datasource()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "file": stem,
            "url": "na",
            "extract_from": "zip",
            "origin": "STOP_A: Origin",
            "destination": "STOP_B: Destination",
            "name": "A to B",
            "route": "R1: 1 (Test Route)",
        },
        options={},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"refresh_interval": 15, "offset": 0, "real_time": True}
    )

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "real_time"

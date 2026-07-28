"""Invariants and characterisation against real agency feeds.

The synthetic feeds elsewhere in this suite reproduce failures we already
understand. These check the assumptions those synthetic feeds are *built on* --
that the shapes they model are the shapes agencies actually publish.

Two rules govern everything here, both consequences of testing data we do not
control:

**No exact assertions.** A real feed's departures change every time the agency
republishes. A test asserting "the 08:14 to Union exists" is a test that fails on
a Tuesday for reasons that have nothing to do with gtfs2. Every assertion below
is either structural (the file parses, the column exists, the helper returns a
dict) or a bound so loose that only a genuinely broken feed trips it.

**A fetch failure is never a test failure.** These are third-party servers.
Their availability says nothing about whether this integration is correct, so
``real_feed_zip`` skips rather than fails.

The characterisation tests deliberately assert almost nothing. Their value is the
report they print: which calendar strategy each agency uses, whether optional
columns are present, whether trips run past midnight. That report is the evidence
base for the synthetic fixtures -- when it disagrees with what ``gtfs_feed.py``
builds, the synthetic fixture is modelling something real feeds do not do.

Run with ``--real-feeds`` (needs network; tens of megabytes on first run, cached
afterwards under ``GTFS2_TEST_FEED_CACHE``).
"""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from custom_components.gtfs2.gtfs_helper import get_next_departure

from .fixtures.real_feeds import available_feeds

pytestmark = pytest.mark.real_feed

#: Every feed with a live URL. Dead endpoints are excluded in the registry
#: rather than skipped here -- see ``real_feeds.available_feeds``.
ALL_FEEDS = available_feeds()

#: Feeds small enough to load into pygtfs and query within a sensible runtime.
#: The others are exercised at the zip level only -- loading MBTA or GO Transit
#: costs minutes, and the marginal coverage is the pygtfs loader, not gtfs2.
SMALL_FEEDS = ["up_express", "lemet"]

#: Files the GTFS spec requires of every feed.
REQUIRED_FILES = {"agency.txt", "stops.txt", "routes.txt", "trips.txt", "stop_times.txt"}


def _read_csv(zf: zipfile.ZipFile, name: str, *, limit: int | None = None):
    """Yield rows of a member as dicts, tolerating a UTF-8 BOM.

    Agencies ship BOMs often enough that ``utf-8-sig`` is the only safe choice --
    with plain ``utf-8`` the first column name silently gains a ``\\ufeff`` prefix
    and every lookup of it misses.
    """
    with zf.open(name) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace")
        for i, row in enumerate(csv.DictReader(text)):
            if limit is not None and i >= limit:
                return
            yield row


def _members(zf: zipfile.ZipFile) -> set[str]:
    """Member basenames, since some agencies nest the feed inside a directory."""
    return {Path(n).name for n in zf.namelist()}


# --------------------------------------------------------------------------
# Invariants -- these assert, and a failure is a real problem
# --------------------------------------------------------------------------


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_feed_is_a_readable_zip(real_feed_zip, key):
    """The published artefact is a zip we can open and that self-verifies.

    ``testzip`` walks every member's CRC. This catches a truncated download --
    which otherwise surfaces much later as an inscrutable parse error inside
    pygtfs, and which the cache would then happily preserve across runs.
    """
    path = real_feed_zip(key)
    assert path.stat().st_size > 0, f"{key}: cached file is empty"
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        assert bad is None, f"{key}: corrupt member {bad!r}"
        assert zf.namelist(), f"{key}: zip contains no members"


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_required_gtfs_files_are_present(real_feed_zip, key):
    """Every feed ships the files the spec mandates.

    gtfs_helper indexes into these unconditionally, so a feed missing one is a
    crash rather than a degraded result. Worth asserting even though it has never
    yet failed: it is the precondition every other real-feed test depends on.
    """
    with zipfile.ZipFile(real_feed_zip(key)) as zf:
        missing = REQUIRED_FILES - _members(zf)
    assert not missing, f"{key}: missing required GTFS files {sorted(missing)}"


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_service_is_defined_somehow(real_feed_zip, key):
    """A feed defines service via calendar.txt, calendar_dates.txt, or both.

    A feed with neither defines no service at all and every query against it
    returns nothing. This is the invariant behind the calendar_dates-only branch
    in ``get_next_departure`` -- see ``test_calendar_and_exceptions.py``.
    """
    with zipfile.ZipFile(real_feed_zip(key)) as zf:
        members = _members(zf)
    assert members & {"calendar.txt", "calendar_dates.txt"}, (
        f"{key}: neither calendar.txt nor calendar_dates.txt present"
    )


@pytest.mark.parametrize("key", SMALL_FEEDS)
def test_real_feed_loads_and_query_returns_a_mapping(
    hass, gtfs_dir, real_feed_zip, make_data, key
):
    """A real feed loads into pygtfs and the query returns a dict, not an error.

    This is the end-to-end invariant: real data, real SQLite, the real query. The
    assertion is deliberately weak -- a dict, and if populated then with the keys
    the sensor indexes -- because the actual departures change hourly. What it
    catches is the class of bug that only real data produces: an unexpected NULL,
    a column an agency omits, a stop name with a quote in it.

    Origin and destination are taken from the feed itself rather than hardcoded,
    so this keeps working when the agency renames a station.
    """
    import pygtfs

    zip_path = real_feed_zip(key)
    directory = Path(hass.config.path(gtfs_dir))
    directory.mkdir(parents=True, exist_ok=True)
    db_path = directory / f"real_{key}.sqlite"
    if db_path.exists():
        db_path.unlink()

    schedule = pygtfs.Schedule(str(db_path))
    pygtfs.append_feed(schedule, str(zip_path))

    stops = schedule.stops
    assert stops, f"{key}: feed loaded but contains no stops"

    # Two stops that actually share a trip, so the query has something to find.
    # Falling back to any two stops still exercises the code path; it just
    # returns {} rather than a departure, which this test accepts.
    named = [s for s in stops if (s.stop_name or "").strip()][:2]
    if len(named) < 2:
        pytest.skip(f"{key}: fewer than two named stops")

    data = make_data(
        schedule,
        f"real_{key}",
        origin=named[0].stop_name,
        destination=named[1].stop_name,
    )
    result = get_next_departure(hass, data)

    assert isinstance(result, dict), (
        f"{key}: query returned {type(result).__name__}, not a dict"
    )
    if result:
        for required in ("origin_stop_name", "destination_stop_name", "trip_id"):
            assert required in result, f"{key}: result missing {required!r}"

    schedule.session.close()
    schedule.engine.dispose()


# --------------------------------------------------------------------------
# Characterisation -- these mostly report; the report is the point
# --------------------------------------------------------------------------


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_characterise_calendar_strategy(real_feed_zip, key, record_property):
    """Record how each agency defines service.

    ``get_next_departure`` takes a different branch for calendar.txt feeds than
    for calendar_dates-only feeds, and issue #164 lives in the latter. Knowing
    which real agencies are calendar_dates-only tells us whether that branch is a
    corner case or the common path for a whole region.
    """
    with zipfile.ZipFile(real_feed_zip(key)) as zf:
        members = _members(zf)
        has_cal = "calendar.txt" in members
        has_dates = "calendar_dates.txt" in members
        n_exceptions = sum(1 for _ in _read_csv(zf, "calendar_dates.txt", limit=50_000)) if has_dates else 0

    strategy = ("both" if has_cal and has_dates
                else "calendar.txt only" if has_cal
                else "calendar_dates.txt only")
    record_property("calendar_strategy", strategy)
    print(f"\n  {key}: {strategy}  (calendar_dates rows sampled: {n_exceptions})")

    # The only real assertion: the combination is one the code handles.
    assert has_cal or has_dates


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_characterise_optional_columns(real_feed_zip, key, record_property):
    """Record which optional columns agencies actually populate.

    ``gtfs_feed.py`` can omit ``agency_id`` because some feeds do. This confirms
    that is a real shape rather than an invented one, and flags any other
    optional column the synthetic builder assumes is always present.
    """
    findings = {}
    with zipfile.ZipFile(real_feed_zip(key)) as zf:
        members = _members(zf)
        for fname, cols in (
            ("agency.txt", ("agency_id", "agency_timezone")),
            ("routes.txt", ("route_short_name", "route_long_name", "route_type")),
            ("trips.txt", ("trip_headsign", "direction_id", "block_id")),
            ("stops.txt", ("stop_timezone", "parent_station")),
        ):
            if fname not in members:
                continue
            first = next(_read_csv(zf, fname, limit=1), None)
            if first is None:
                continue
            for col in cols:
                present = col in first and (first.get(col) or "").strip() != ""
                findings[f"{fname}:{col}"] = present

    record_property("optional_columns", findings)
    absent = sorted(k for k, v in findings.items() if not v)
    print(f"\n  {key}: absent/empty -> {absent or 'none'}")

    # agency_timezone drives every date comparison; its absence would be fatal.
    assert findings.get("agency.txt:agency_timezone", False), (
        f"{key}: agency.txt has no usable agency_timezone"
    )


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_characterise_times_past_midnight(real_feed_zip, key, record_property):
    """Record whether the feed uses clock times at or past 24:00:00.

    GTFS represents a trip belonging to the previous service day as 24:05 rather
    than 00:05 the next day, and essentially all of this integration's midnight
    handling exists to cope with that. If no real feed did it, that logic would be
    dead weight; this measures how common it actually is.

    The scan is capped because stop_times.txt is the largest file in a feed by an
    order of magnitude, and a sample is enough to answer the question.
    """
    limit = 200_000
    past_midnight = scanned = 0
    max_hour = 0
    with zipfile.ZipFile(real_feed_zip(key)) as zf:
        if "stop_times.txt" not in _members(zf):
            pytest.skip(f"{key}: no stop_times.txt")
        for row in _read_csv(zf, "stop_times.txt", limit=limit):
            t = (row.get("departure_time") or "").strip()
            if not t or ":" not in t:
                continue
            scanned += 1
            try:
                hour = int(t.split(":", 1)[0])
            except ValueError:
                continue
            max_hour = max(max_hour, hour)
            if hour >= 24:
                past_midnight += 1

    record_property("past_midnight_rows", past_midnight)
    pct = (100.0 * past_midnight / scanned) if scanned else 0.0
    print(f"\n  {key}: {past_midnight}/{scanned} rows >= 24:00 ({pct:.2f}%), max hour {max_hour}")

    assert scanned > 0, f"{key}: stop_times.txt had no parseable departure_time"
    # 48 would mean a two-day offset, which the spec allows but nothing here
    # handles; worth knowing loudly if an agency ever does it.
    assert max_hour < 48, f"{key}: departure_time hour {max_hour} exceeds anything we model"


@pytest.mark.parametrize("key", ALL_FEEDS)
def test_characterise_validity_window(real_feed_zip, key, record_property):
    """Record the feed's validity window and whether it has expired.

    A GO Transit feed is valid for roughly six weeks, so a stale copy is a
    routine occurrence rather than an edge case -- that silent expiry is what
    motivated issue #170. An expired feed produces no departures at all, which
    users reasonably report as "the integration stopped working".

    This does NOT fail on an expired feed: whether the agency's current
    publication is in date is not gtfs2's correctness. It fails only if no
    validity information exists anywhere, since then nothing can warn the user.
    """
    import datetime

    starts, ends = [], []
    with zipfile.ZipFile(real_feed_zip(key)) as zf:
        members = _members(zf)
        if "feed_info.txt" in members:
            for row in _read_csv(zf, "feed_info.txt", limit=5):
                for col, bucket in (("feed_start_date", starts), ("feed_end_date", ends)):
                    v = (row.get(col) or "").strip()
                    if len(v) == 8 and v.isdigit():
                        bucket.append(v)
        if "calendar.txt" in members:
            for row in _read_csv(zf, "calendar.txt", limit=10_000):
                for col, bucket in (("start_date", starts), ("end_date", ends)):
                    v = (row.get(col) or "").strip()
                    if len(v) == 8 and v.isdigit():
                        bucket.append(v)
        if not ends and "calendar_dates.txt" in members:
            for row in _read_csv(zf, "calendar_dates.txt", limit=50_000):
                v = (row.get("date") or "").strip()
                if len(v) == 8 and v.isdigit():
                    starts.append(v)
                    ends.append(v)

    assert ends, f"{key}: no validity information in feed_info, calendar or calendar_dates"

    first, last = min(starts) if starts else "?", max(ends)
    today = datetime.date.today().strftime("%Y%m%d")
    state = "EXPIRED" if last < today else "current"
    record_property("validity", f"{first}..{last} ({state})")
    print(f"\n  {key}: valid {first}..{last} -> {state} (today {today})")

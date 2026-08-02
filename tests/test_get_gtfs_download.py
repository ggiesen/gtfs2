"""Datasource refresh over HTTP: what happens when the download does not work.

Issue #168. These reproduce three behaviours of ``get_gtfs`` when
``extract_from`` is ``url`` and the fetch fails or returns something that is not
a feed. Every one is deterministic: no clock, no agency, no feed contents, and
no network. ``responses`` intercepts the request, so the failure is whatever the
test says it is.

Why that matters here: this issue could not be reproduced on request, and the
usual reason is that reproducing needs a specific state -- an existing
datasource, an update rather than a first setup, and a server returning
something other than a feed. All three are set up explicitly below.

The tests marked FAILS ON MAIN describe what a user expects. PR #169 changes
these paths; this file is what it can be judged against.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import responses

from custom_components.gtfs2.gtfs_helper import get_gtfs

from .fixtures.gtfs_feed import CalendarEntry, Trip

FEED_URL = "https://transit.example/feed.zip"


def _every_day() -> CalendarEntry:
    return CalendarEntry(
        service_id="S1", monday=1, tuesday=1, wednesday=1, thursday=1,
        friday=1, saturday=1, sunday=1,
    )


@pytest.fixture
def existing_datasource(hass, gtfs_dir, make_schedule):
    """A datasource that is already present and working.

    Reproducing #168 needs an *existing* feed to lose. A first-time setup has
    nothing to delete, which is why the failure is invisible during onboarding
    and only shows up on a refresh.
    """

    def _make():
        schedule, name = make_schedule(
            calendar=[_every_day()],
            trips=[
                Trip(
                    trip_id="T1", service_id="S1",
                    stop_times=[
                        ("STOP_A", "23:50:00", "23:50:00"),
                        ("STOP_B", "23:59:00", "23:59:00"),
                    ],
                )
            ],
        )
        directory = Path(hass.config.path(gtfs_dir))
        zip_path = directory / f"{name}.zip"
        sqlite_path = directory / f"{name}.sqlite"
        assert zip_path.exists(), "precondition: the feed archive should exist"
        assert sqlite_path.exists(), "precondition: the database should exist"
        # Close the session so Windows/NFS style locks do not confuse the
        # deletion behaviour under test.
        schedule.session.close()
        schedule.engine.dispose()
        return name, zip_path, sqlite_path

    return _make


def _data(name: str) -> dict:
    return {
        "file": name,
        "url": FEED_URL,
        "extract_from": "url",
    }


@responses.activate
async def test_failed_refresh_destroys_the_existing_datasource(
    hass, gtfs_dir, existing_datasource
):
    """FAILS ON MAIN -- issue #168.

    A refresh whose download fails leaves the datasource with neither its
    archive nor its database. ``get_gtfs`` deletes both *before* fetching::

        if update and data["extract_from"] == "url" and os.path.exists(...):
            remove_datasource(hass, path, filename, True)

    so a transient network error costs the user their existing data until the
    next successful refresh. Anyone refreshing on a weekly automation loses a
    week of departures to one bad request.

    Keeping the old copy until a replacement has arrived is the fix; that is what
    PR #169 does.
    """
    name, zip_path, sqlite_path = existing_datasource()
    responses.add(responses.GET, FEED_URL, body=ConnectionError("network is down"))

    result = get_gtfs(hass, gtfs_dir, _data(name), update=True)

    assert result == "no_data_file", (
        f"a failed download should report failure, got {result!r}"
    )
    assert zip_path.exists() or sqlite_path.exists(), (
        "the download failed and BOTH the existing archive and database were "
        "deleted, so the datasource is now empty. The previous copy was still "
        "usable and should have been kept until a replacement arrived."
    )


@responses.activate
async def test_http_error_body_is_not_stored_as_the_feed(
    hass, gtfs_dir, existing_datasource
):
    """FAILS ON MAIN -- issue #168.

    The response is written to disk without checking its status, so an error
    page becomes ``<file>.zip``::

        r = requests.get(url, headers=_headers, allow_redirects=True)
        open(os.path.join(gtfs_dir, file), "wb").write(r.content)

    There is no ``raise_for_status``, so a 404 or a maintenance page is stored
    as the archive and the function carries on as though the refresh worked.

    The sharper half is the return value: the caller cannot tell this from
    success. Extraction then fails later on something that was never a zip, and
    the error surfaces far from its cause.
    """
    name, zip_path, _ = existing_datasource()
    responses.add(
        responses.GET, FEED_URL,
        body="<html><body>404 Not Found</body></html>",
        status=404, content_type="text/html",
    )

    result = get_gtfs(hass, gtfs_dir, _data(name), update=True)

    # The download is written to <file>.zip and then renamed to <file>_temp.zip
    # before extraction, so checking only <file>.zip finds nothing and passes for
    # the wrong reason. Follow the body wherever it landed.
    directory = zip_path.parent
    candidates = [
        directory / f"{name}.zip",
        directory / f"{name}_temp.zip",
        directory / f"{name}_temp_out.zip",
    ]
    stored = {
        p.name: p.read_bytes()[:80]
        for p in candidates
        if p.exists() and p.read_bytes()[:6].startswith(b"<html")
    }
    assert not stored, (
        f"the 404 error page was written to disk as the feed archive: {stored}. "
        "The response status is never checked before the body is stored."
    )
    assert result in ("no_data_file", "no_zip_file", None), (
        f"a 404 should be reported as a failure, but get_gtfs returned {result!r}. "
        "'extracting' is what a legitimate in-progress unpack returns, so the "
        "caller cannot tell a dead URL from a feed that is still being unpacked, "
        "and check_extracting() will keep reporting it as busy."
    )


@responses.activate
async def test_a_200_that_is_not_a_zip_is_rejected(
    hass, gtfs_dir, existing_datasource
):
    """FAILS ON MAIN -- issue #168, the case a status check alone would miss.

    Agencies serve maintenance pages and login redirects with a 200. Checking
    the status is necessary but not sufficient: the body still has to be a zip.
    ``zipfile.is_zipfile`` is the cheap check, and the archive is on disk by the
    time it could be run.
    """
    name, zip_path, _ = existing_datasource()
    responses.add(
        responses.GET, FEED_URL,
        body="Service temporarily unavailable, please try later",
        status=200, content_type="text/plain",
    )

    result = get_gtfs(hass, gtfs_dir, _data(name), update=True)

    import zipfile

    # Same trap as the 404 case: the body is renamed to <file>_temp.zip before
    # extraction, so guarding on <file>.zip alone makes this pass vacuously.
    directory = zip_path.parent
    written = [
        p for p in (
            directory / f"{name}.zip",
            directory / f"{name}_temp.zip",
            directory / f"{name}_temp_out.zip",
        )
        if p.exists()
    ]
    assert written, (
        "expected the downloaded body to be somewhere on disk; if this fires, "
        "the flow changed and this test needs updating rather than trusting"
    )
    not_zips = {p.name: p.read_bytes()[:60] for p in written if not zipfile.is_zipfile(p)}
    assert not not_zips, (
        f"a plain-text body served with 200 was stored as the feed archive: "
        f"{not_zips}. Checking the status is necessary but not sufficient -- "
        "agencies serve maintenance pages and login redirects with 200, so the "
        "content has to be verified as a zip."
    )


@responses.activate
async def test_request_has_a_timeout(hass, gtfs_dir, existing_datasource):
    """FAILS ON MAIN -- issue #168.

    ``requests.get`` is called with no ``timeout``, so a server that accepts the
    connection and then stops sending holds the caller indefinitely. In Home
    Assistant that is an executor thread pinned for as long as the peer keeps the
    socket open, which is unbounded rather than merely slow.

    Asserted by inspection rather than by hanging a test: reproducing it for real
    would mean a test that never finishes, which is worse than the bug.
    """
    import inspect

    from custom_components.gtfs2 import gtfs_helper

    source = inspect.getsource(gtfs_helper.get_gtfs)
    call = next(
        (line.strip() for line in source.splitlines() if "requests.get(" in line),
        None,
    )
    assert call is not None, "expected get_gtfs to fetch the feed with requests.get"
    assert "timeout" in call, (
        f"the feed download has no timeout: {call!r}. A peer that accepts the "
        "connection and then stalls holds an executor thread indefinitely."
    )


@responses.activate
async def test_successful_refresh_still_replaces_the_datasource(
    hass, gtfs_dir, existing_datasource, tmp_path
):
    """Control: a good download must still replace the old feed.

    Guards the obvious wrong fix. "Never delete anything" would make the three
    tests above pass while leaving users permanently on a stale feed, so this
    pins that a successful refresh does update the data.
    """
    from .fixtures.gtfs_feed import build_feed

    name, zip_path, _ = existing_datasource()
    replacement = tmp_path / "replacement.zip"
    build_feed(
        replacement,
        calendar=[_every_day()],
        trips=[
            Trip(
                trip_id="T2_REPLACED", service_id="S1",
                stop_times=[
                    ("STOP_A", "10:00:00", "10:00:00"),
                    ("STOP_B", "10:30:00", "10:30:00"),
                ],
            )
        ],
    )
    responses.add(
        responses.GET, FEED_URL, body=replacement.read_bytes(),
        status=200, content_type="application/zip",
    )

    result = get_gtfs(hass, gtfs_dir, _data(name), update=True)

    assert zip_path.exists(), "a successful refresh should leave an archive in place"
    import zipfile

    assert zipfile.is_zipfile(zip_path), "the stored archive should be a real zip"
    assert result not in ("no_data_file", "no_zip_file"), (
        f"a successful download reported failure: {result!r}"
    )

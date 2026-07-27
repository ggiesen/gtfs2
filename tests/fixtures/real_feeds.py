"""Registry of real-world GTFS feeds, downloaded on demand.

Why these exist alongside the synthetic feeds
---------------------------------------------

The synthetic feeds in ``gtfs_feed.py`` reproduce failures we already understand.
Real feeds catch the ones we do not: agencies that omit optional columns, ship
non-UTF-8 text, use ``calendar_dates.txt`` exclusively, run trips past 26:00, or
simply publish enough rows to make a missing index matter.

Selection is deliberate rather than arbitrary. Each entry is either a feed the
maintainer works with, a feed named repeatedly in the issue tracker, or one we
depend on ourselves:

===============  =======  ===========================================
feed             country  why it is here
===============  =======  ===========================================
sncf             FR       the maintainer's own feed (TER); 23 mentions
lemet            FR       small French feed, quick to fetch
mbta             US       most-cited feed in the issue tracker
rnv              DE       cited in several realtime reports
up_express       CA       ours; small, calendar.txt, ~6 month validity
go_transit       CA       ours; large, ~6 week validity
metro_north      US       cited in feed-parsing reports
===============  =======  ===========================================

How they are used
-----------------

Never for exact assertions. A real feed's departures change every time the
agency republishes, so a test asserting "the 08:14 to Union exists" is a test
that fails on a Tuesday. These feeds are used for two things:

* **invariants** -- the feed loads, the helpers return the right *shape*, and
  nothing raises. A crash on real data is a bug regardless of the data.
* **characterisation** -- recording which real-world shapes actually occur, so
  the synthetic feeds can be checked against reality rather than against our
  assumptions about it.

They are opt-in (``--real-feeds``) and skipped by default, because CI should not
depend on seven third-party servers being reachable.
"""

from __future__ import annotations

import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RealFeed:
    key: str
    name: str
    country: str
    url: str
    note: str = ""


FEEDS: dict[str, RealFeed] = {
    "sncf": RealFeed(
        "sncf",
        "SNCF TGV, Intercites et TER",
        "FR",
        "https://eu.ftp.opendatasoft.com/sncf/plandata/Export_OpenData_SNCF_GTFS_NewTripId.zip",
        "The maintainer's feed. Referenced throughout the issue tracker as 'TER'.",
    ),
    "lemet": RealFeed(
        "lemet",
        "LE MET' (Metz)",
        "FR",
        "https://data.lemet.fr/documents/LEMET-gtfs.zip",
        "Small French urban feed; cheap to fetch, useful as a fast French case.",
    ),
    "mbta": RealFeed(
        "mbta",
        "MBTA (Boston)",
        "US",
        "https://cdn.mbta.com/MBTA_GTFS.zip",
        "Most-cited feed in the issue tracker. Large, heavy use of optional fields.",
    ),
    "rnv": RealFeed(
        "rnv",
        "Rhein-Neckar-Verkehr",
        "DE",
        "https://rnv-dds-prod-gtfs.azurewebsites.net/latest/gtfs.zip",
        "Cited in several realtime reports.",
    ),
    "up_express": RealFeed(
        "up_express",
        "Metrolinx UP Express",
        "CA",
        "https://assets.metrolinx.com/raw/upload/Documents/Metrolinx/Open%20Data/UP-GTFS.zip",
        "Small rail feed, route_type 2, roughly six-month validity window.",
    ),
    "go_transit": RealFeed(
        "go_transit",
        "Metrolinx GO Transit",
        "CA",
        "https://assets.metrolinx.com/raw/upload/Documents/Metrolinx/Open%20Data/GO-GTFS.zip",
        "Large regional feed with a roughly six-week validity window, so it "
        "expires often. Its silent expiry is what motivated issue #170.",
    ),
    "metro_north": RealFeed(
        "metro_north",
        "MTA Metro-North",
        "US",
        "https://rrgtfsfeeds.s3.amazonaws.com/gtfsmnr.zip",
        "Cited in feed-parsing reports.",
    ),
}


def cache_dir() -> Path:
    """Where downloaded feeds live between runs.

    Overridable with ``GTFS2_TEST_FEED_CACHE`` so CI can point at a persistent
    cache and avoid re-downloading tens of megabytes on every job.
    """
    env = os.environ.get("GTFS2_TEST_FEED_CACHE")
    base = Path(env) if env else Path.home() / ".cache" / "gtfs2-test-feeds"
    base.mkdir(parents=True, exist_ok=True)
    return base


def fetch(feed: RealFeed, *, timeout: int = 300, force: bool = False) -> Path:
    """Download a feed if not already cached, and return its path.

    Deliberately tolerant: these are third-party servers and a failure here is
    an environment problem, not a defect in gtfs2. Callers are expected to skip
    rather than fail when this raises.
    """
    target = cache_dir() / f"{feed.key}.zip"
    if target.exists() and target.stat().st_size > 0 and not force:
        return target

    tmp = target.with_suffix(".zip.part")
    request = urllib.request.Request(
        feed.url, headers={"User-Agent": "gtfs2-tests/1.0 (+https://github.com/vingerha/gtfs2)"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        tmp.write_bytes(response.read())
    tmp.replace(target)
    return target

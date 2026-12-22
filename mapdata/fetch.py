"""Download the inputs: Geofabrik's regional extracts of Japan, and (only on
request) a fresh snapshot of the famous-mountain lists from Wikidata.

Downloading is separate from building so that rebuilding never hits the
servers again. Be considerate of both:
  - one connection at a time, no parallel downloads
  - files already in the cache are not downloaded again unless --force is given
  - only failures that may be temporary are retried, no sooner than the server asks for
  - Wikidata is queried only with --refresh-mountains: three queries, with a pause in between
"""

import datetime
import email.utils
import http.client
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

from . import MapdataError

GEOFABRIK_URL = "https://download.geofabrik.de/asia/japan/{region}-latest.osm.pbf"
REGIONS = ("hokkaido", "tohoku", "kanto", "chubu", "kansai", "chugoku", "shikoku", "kyushu")
SOURCES_FILE = "sources.json"

# A real regional extract is at least 90 MB. Anything below 1 MB is an error page
# served with status 200.
MINIMUM_SIZE = 1_000_000

TIMEOUT_S = 120
ATTEMPTS = 3
RETRY_WAIT_S = 10.0
# Give up rather than wait longer than this when the server sends Retry-After.
MAX_RETRY_WAIT_S = 300.0

SPARQL_URL = "https://query.wikidata.org/sparql"
# Wikidata item -> tier. The 200 and 300 lists each add 100 mountains to the
# previous list, about 300 in total. A mountain on several lists keeps the lowest tier.
MEIZAN_LISTS = {
    "Q1156761": 1,     # 日本百名山 (100 Famous Japanese Mountains, Kyuya Fukada, 1964)
    "Q11086204": 2,    # 日本二百名山
    "Q11507122": 3,    # 日本三百名山
}
MEIZAN_SNAPSHOT = os.path.join("data", "meizan.json")
# Fewer than this means the query or the Wikidata modeling has changed.
MEIZAN_MINIMUM_COUNT = 280


def user_agent(contact: Optional[str]) -> str:
    return f"fieldmammoth-osm-data/1.0 (+{contact})" if contact else "fieldmammoth-osm-data/1.0"


def extract_path(cache_dir: str, region: str) -> str:
    return os.path.join(cache_dir, f"{region}-latest.osm.pbf")


# ---------------------------------------------------------------- HTTP

def _retry_after_s(value: Optional[str]) -> float:
    """Seconds to wait for a Retry-After header (a number of seconds or an HTTP date)."""
    if not value:
        return 0.0
    if value.strip().isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
        return (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def _get(url: str, agent: str, read: Callable):
    """Request `url` and return read(response), retrying failures that may be temporary."""
    request = urllib.request.Request(url, headers={"User-Agent": agent})
    for attempt in range(1, ATTEMPTS + 1):
        wait_s = RETRY_WAIT_S
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                return read(response)
        except urllib.error.HTTPError as error:
            error.close()
            failure = error
            if error.code != 429 and error.code < 500:
                break
            wait_s = max(wait_s, _retry_after_s(error.headers.get("Retry-After")))
        except (OSError, http.client.HTTPException) as error:     # OSError covers URLError and timeouts
            failure = error
        print(f"Attempt {attempt}/{ATTEMPTS} failed: {failure}", flush=True)
        if attempt == ATTEMPTS:
            break
        if wait_s > MAX_RETRY_WAIT_S:
            raise MapdataError(f"{url}: {failure}; the server asks to retry after {wait_s:.0f} s")
        time.sleep(wait_s)
    raise MapdataError(f"{url}: {failure}") from failure


# ---------------------------------------------------------------- regional extracts

def _record_source(cache_dir: str, region: str, entry: dict) -> None:
    """Remember which dated extract a region came from (the -latest URL redirects
    to it), so that a build can state the OSM snapshot it was made from."""
    sources = load_sources(cache_dir)
    sources[region] = entry
    with open(os.path.join(cache_dir, SOURCES_FILE), "w", encoding="utf-8") as f:
        json.dump(sources, f, ensure_ascii=False, indent=1, sort_keys=True)


def load_sources(cache_dir: str) -> dict:
    """What _record_source has written so far: {region: {"url": ..., ...}}."""
    path = os.path.join(cache_dir, SOURCES_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as error:
        raise MapdataError(f"{path} is not valid JSON ({error}); delete it") from error


def download_region(region: str, cache_dir: str, agent: str) -> None:
    """Download one regional extract into the cache.

    The file gets its real name only once it is complete, so whatever has that
    name can be trusted by later runs.
    """
    path = extract_path(cache_dir, region)
    partial = path + ".part"

    def save(response) -> dict:
        with open(partial, "wb") as out:
            shutil.copyfileobj(response, out, 1 << 20)
        size = os.path.getsize(partial)
        # http.client does not report a connection that closes early when the body
        # is read in chunks.
        expected = response.headers.get("Content-Length")
        if expected is not None and size != int(expected):
            raise ConnectionError(f"connection closed after {size:,} of {int(expected):,} bytes")
        return {"url": response.geturl(), "last_modified": response.headers.get("Last-Modified"),
                "bytes": size}

    try:
        source = _get(GEOFABRIK_URL.format(region=region), agent, save)
        if source["bytes"] < MINIMUM_SIZE:
            raise MapdataError(f"{source['url']}: only {source['bytes']:,} bytes; probably an error page")
        os.replace(partial, path)
    finally:
        if os.path.exists(partial):
            os.remove(partial)
    source["downloaded"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    _record_source(cache_dir, region, source)
    print(f"{region}: downloaded {source['bytes'] / 1e6:.0f} MB from {source['url']}", flush=True)


def fetch(regions: list, cache_dir: str, agent: str, force: bool) -> None:
    """Download the extracts that are not cached yet. Stops at the first failure;
    running it again continues with the missing regions."""
    os.makedirs(cache_dir, exist_ok=True)
    for region in regions:
        path = extract_path(cache_dir, region)
        if os.path.exists(path) and not force:
            print(f"{region}: cached ({os.path.getsize(path) / 1e6:.0f} MB)")
        else:
            download_region(region, cache_dir, agent)
    total = sum(os.path.getsize(extract_path(cache_dir, region)) for region in regions)
    print(f"Done: {len(regions)} region(s), {total / 1e9:.2f} GB in {cache_dir}")


# ---------------------------------------------------------------- famous mountains

def _query_mountain_list(list_id: str, agent: str) -> list:
    query = f"""
        SELECT ?m ?label ?coord ?ele WHERE {{
          ?m wdt:P361 wd:{list_id} .
          OPTIONAL {{ ?m wdt:P625 ?coord }}
          OPTIONAL {{ ?m wdt:P2044 ?ele }}
          OPTIONAL {{ ?m rdfs:label ?label FILTER(LANG(?label) = "ja") }}
        }}"""
    url = SPARQL_URL + "?" + urllib.parse.urlencode({"format": "json", "query": query})
    body = _get(url, agent, lambda response: response.read())
    try:
        return json.loads(body)["results"]["bindings"]
    except (ValueError, KeyError) as error:      # a query that times out returns truncated JSON
        raise MapdataError(f"unexpected response from Wikidata for {list_id}: {error!r}") from error


def refresh_meizan(path: str, agent: str) -> None:
    """Query Wikidata and rewrite the mountain list snapshot at `path`
    ({wikidata id: {"格": tier, "名前": Japanese label, "経度": lon, "緯度": lat,
    "標高": elevation}}).

    The snapshot is kept in the repository so that a build does not depend on the
    current state of Wikidata. Coordinates are used to match peaks that carry no
    wikidata tag in OSM, and the elevation fills in peaks without `ele`. Some
    Wikidata coordinates are coarse; those mountains are matched through
    meizan.MAIN_PEAKS instead.
    """
    members: dict = {}
    for list_id, tier in MEIZAN_LISTS.items():
        if members:
            time.sleep(1.0)
        for row in _query_mountain_list(list_id, agent):
            qid = row["m"]["value"].rsplit("/", 1)[1]
            entry = members.setdefault(qid, {"格": tier, "名前": row.get("label", {}).get("value", "")})
            entry["格"] = min(entry["格"], tier)
            # A value that is recorded as unknown comes back as a URI instead.
            point = re.match(r"Point\((\S+) (\S+)\)", row.get("coord", {}).get("value", ""))
            if point and "経度" not in entry:
                entry["経度"], entry["緯度"] = float(point[1]), float(point[2])
            try:
                entry.setdefault("標高", float(row["ele"]["value"]))
            except (KeyError, ValueError):
                pass

    if len(members) < MEIZAN_MINIMUM_COUNT:
        raise MapdataError(f"Wikidata returned only {len(members)} mountains "
                           f"(expected {MEIZAN_MINIMUM_COUNT} or more)")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    partial = path + ".part"
    with open(partial, "w", encoding="utf-8") as f:
        json.dump(members, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(partial, path)
    by_tier = {t: sum(1 for m in members.values() if m["格"] == t) for t in (1, 2, 3)}
    print(f"Mountain lists: wrote {len(members)} mountains to {path} "
          f"(100 list {by_tier[1]}, 200 list {by_tier[2]}, 300 list {by_tier[3]})")

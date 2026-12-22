"""Build mapdata.mbtiles and searchindex.sqlite from the cached regional extracts.

Pipeline, per region:
  1. osmium keeps only features that can become a river, road, bridge or peak label
  2. features are classified and lines of the same name (and grade) joined at shared end points
  3. each joined line gets its minimum zoom from its length, and label anchors along it
  4. lines and anchors are appended to one newline-delimited GeoJSON file per layer
  5. search-only features (places, water, coast, huts) are read from a second export
Then, once for all regions: search rows are de-duplicated and written, tippecanoe
builds the tileset, and the self-checks re-open both outputs.

Regions are processed one at a time to keep memory bounded. Geofabrik extracts
overlap slightly at their borders, so features are de-duplicated by OSM id. A
river crossing a regional border is split in the tiles (and merged again in the
search index); in Japan this only affects a handful of rivers.
"""

import collections
import contextlib
import os
from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from . import checks, meizan, osmium, search_index, tiles
from .geometry import distances_km, merge_segments, midpoint, representative_point
from .labels import (BRIDGE_MINZOOM, RIVER_LENGTH_TO_MINZOOM, ROAD_LENGTH_TO_MINZOOM, WIDE_VIEW_MAXZOOM,
                     label_points, label_priority, minzoom_for, mountain_minzoom, mountain_priority)
from .search_index import BridgePiece, RiverPiece, make_row
from .tags import classify, feature_name, mountain_type, parse_elevation, road_grade

LINE_ZOOMS = {"rivers": RIVER_LENGTH_TO_MINZOOM, "roads": ROAD_LENGTH_TO_MINZOOM}
# Attribute that holds the grade. The keys differ because the meanings do: 種類 is
# the raw waterway value, 太さ our three-level road grade.
GRADE_ATTRIBUTES = {"rivers": "種類", "roads": "太さ"}


@dataclass
class BuildResult:
    """What the regions produced, for the search index and the self-checks."""
    meizan: meizan.MeizanIndex
    # OSM ids already used. Geofabrik's extracts overlap at their borders.
    seen_ids: set = field(default_factory=set)
    feature_counts: collections.Counter = field(default_factory=collections.Counter)

    search_rows: list = field(default_factory=list)          # roads and peaks
    river_pieces: list = field(default_factory=list)
    bridge_pieces: list = field(default_factory=list)

    # For the self-checks.
    found_names: set = field(default_factory=set)            # river, road and bridge names
    found_mountains: dict = field(default_factory=dict)      # region -> peak names
    region_counts: dict = field(default_factory=dict)        # region -> {"rivers": n, ...}
    wide_rivers: list = field(default_factory=list)          # (name, km) shown at overview zooms
    wide_mountains: list = field(default_factory=list)       # (name, elevation) of unlisted peaks, likewise
    sample_lines: dict = field(default_factory=dict)         # name -> (km, line)
    sample_peak: Optional[tuple] = None                      # (point, minimum zoom)


class Peak(NamedTuple):
    name: str
    kind: str                     # 山頂 / 峠 / 鞍部
    elevation_m: Optional[float]
    point: tuple
    wikidata_id: Optional[str]


class RegionFeatures(NamedTuple):
    rivers: dict                  # (name, waterway type) -> [line, ...]
    roads: dict                   # (name, grade) -> [line, ...]
    bridges: list                 # [(name, line), ...]
    peaks: list


def process_region(pbf_path: str, work_dir: str, layers: dict, result: BuildResult) -> None:
    region = osmium.region_of(pbf_path)
    exported = osmium.extract_map_features(pbf_path, work_dir)
    features = _read_region(exported, result.seen_ids)
    os.remove(exported)

    _write_lines("rivers", features.rivers, layers["rivers"], result)
    _collect_river_pieces(features.rivers, region, result)
    _write_lines("roads", features.roads, layers["roads"], result)
    _collect_road_rows(features.roads, region, result)
    _write_bridges(features.bridges, layers["bridges"], region, result)
    _write_peaks(features.peaks, layers["mountains"], region, result)

    # Names are counted once even when a road is split into several grades.
    counts = {"rivers": len({name for name, _ in features.rivers}),
              "roads": len({name for name, _ in features.roads}),
              "bridges": len(features.bridges), "mountains": len(features.peaks)}
    result.region_counts[region] = counts
    print(f"  {region}: {counts['rivers']} river names, {counts['roads']} road names, "
          f"{counts['bridges']} bridges, {counts['mountains']} peaks", flush=True)


def _read_region(path: str, seen_ids: set) -> RegionFeatures:
    """Classify the exported features that no earlier region has used."""
    # Lines are grouped by name before joining. Joining requires identical end
    # points, so same-named rivers far apart never connect, while joining without
    # the name would merge every tributary into its main river at the confluence.
    #
    # Roads are grouped per grade and rivers per waterway type, so a road that
    # turns from public road into a forestry track, or a river that becomes a
    # stream upstream, is split where it changes. That shortens lines and can
    # delay their minimum zoom; check_features watches the landmark rivers.
    features = RegionFeatures(collections.defaultdict(list), collections.defaultdict(list), [], [])
    for feature in osmium.read_features(path):
        # Also skips the area of a closed way whose line has just been read.
        osm_id = osmium.source_id(feature)
        if osm_id in seen_ids:
            continue
        props = feature["properties"]
        kind = classify(props)
        if not kind:
            continue
        name = feature_name(props, kind)

        if kind == "mountains":
            point = representative_point(feature["geometry"])
            if point is None:
                continue
            features.peaks.append(Peak(name, mountain_type(props), parse_elevation(props.get("ele")),
                                       tuple(point), props.get("wikidata")))
        else:
            lines = _lines_of(feature["geometry"])
            if not lines:
                continue
            if kind == "bridges":
                features.bridges.append((name, max(lines, key=len)))
            elif kind == "roads":
                features.roads[(name, road_grade(props))].extend(lines)
            else:
                features.rivers[(name, props["waterway"])].extend(lines)
        seen_ids.add(osm_id)
    return features


def _lines_of(geometry: dict) -> list:
    """The lines of a feature mapped as a way. Areas give their outer ring."""
    kind, coords = geometry["type"], geometry["coordinates"]
    if kind == "LineString":
        lines = [coords]
    elif kind == "MultiLineString":
        lines = coords
    elif kind == "Polygon":
        lines = coords[:1]
    elif kind == "MultiPolygon":
        lines = coords[0][:1]
    else:
        return []
    return [[tuple(point) for point in line] for line in lines if len(line) >= 2]


def _point_geometry(point: tuple) -> dict:
    return {"type": "Point", "coordinates": [round(point[0], 6), round(point[1], 6)]}


def _write_lines(kind: str, groups: dict, out, result: BuildResult) -> None:
    """Join and write the lines of one layer, with their label anchors."""
    # Anchor pools are kept per name, so spacing applies across all lines of a name.
    label_pools: dict = collections.defaultdict(dict)
    for (name, grade), segments in groups.items():
        result.found_names.add(name)
        for chain in merge_segments(segments):
            dists = distances_km(chain)
            # Length is measured per joined line, never summed per name: common
            # names such as 一の沢川 occur dozens of times in one basin, and summing
            # them turns a 2 km stream into a "major river" on the overview map.
            length_km = dists[-1]
            zoom = minzoom_for(length_km, LINE_ZOOMS[kind])
            if kind == "rivers" and zoom <= WIDE_VIEW_MAXZOOM:
                result.wide_rivers.append((name, length_km))
            tiles.write_feature(out, {
                "type": "LineString",
                "coordinates": [[round(x, 6), round(y, 6)] for x, y in chain],
            }, {"名前": name, GRADE_ATTRIBUTES[kind]: grade}, zoom)
            result.feature_counts[kind] += 1
            if name in checks.TILE_SAMPLE_LINES and length_km > result.sample_lines.get(name, (0.0,))[0]:
                result.sample_lines[name] = (length_km, chain)
            priority = label_priority(length_km)
            for point, angle, floor_zoom, band in label_points(chain, dists, label_pools[name]):
                tiles.write_feature(out, _point_geometry(point),
                                    {"名前": name, "角度": angle, "優先度": priority + band},
                                    max(zoom, floor_zoom))


def _collect_river_pieces(groups: dict, region: str, result: BuildResult) -> None:
    """Rivers for the search index, re-joined by name regardless of waterway type:
    to a user a river is one river. The pieces are merged across regions later."""
    by_name = collections.defaultdict(list)
    for (name, _), segments in groups.items():
        by_name[name].extend(segments)
    for name, segments in by_name.items():
        for chain in merge_segments(segments):
            result.river_pieces.append(RiverPiece(name, chain, distances_km(chain)[-1], region))


def _collect_road_rows(groups: dict, region: str, result: BuildResult) -> None:
    """Search rows for roads, one per grade and joined line: a change of grade is a
    real change of road, and results are sorted by distance, so the nearest of
    several same-named roads comes first."""
    for (name, grade), segments in groups.items():
        for chain in merge_segments(segments):
            result.search_rows.append(make_row(name, "road", grade, midpoint(chain), region,
                                               length_km=distances_km(chain)[-1]))


def _write_bridges(bridges: list, out, region: str, result: BuildResult) -> None:
    for name, line in bridges:
        result.found_names.add(name)
        tiles.write_feature(out, _point_geometry(line[len(line) // 2]), {"名前": name}, BRIDGE_MINZOOM)
        result.feature_counts["bridges"] += 1
        result.bridge_pieces.append(BridgePiece(name, line, region))


def _write_peaks(peaks: list, out, region: str, result: BuildResult) -> None:
    result.found_mountains[region] = {peak.name for peak in peaks}
    for name, kind, elevation_m, point, wikidata_id in peaks:
        tier = None
        if kind == "山頂":
            tier, listed_elevation = result.meizan.resolve(name, wikidata_id, point, region)
            if elevation_m is None:
                elevation_m = listed_elevation
        zoom = mountain_minzoom(kind, elevation_m, tier)
        if zoom <= WIDE_VIEW_MAXZOOM and tier is None:
            # Listed mountains are promoted on purpose and excluded from the low-peak check.
            result.wide_mountains.append((name, elevation_m))
        if name == checks.TILE_SAMPLE_MOUNTAIN:
            result.sample_peak = (point, zoom)
        props = {"名前": name, "種類": kind, "優先度": mountain_priority(elevation_m, tier)}
        if tier is not None:
            props["名山"] = tier
        if elevation_m is not None:
            props["標高"] = round(elevation_m)
        tiles.write_feature(out, _point_geometry(point), props, zoom)
        result.feature_counts["mountains"] += 1
        result.search_rows.append(make_row(name, "mountain", kind, point, region, elevation_m=elevation_m))


def build(pbf_paths: list, meizan_path: str, work_dir: str, output_dir: str,
          skip_tiles: bool = False, keep_work: bool = False) -> bool:
    """Run the whole build. Returns True when every self-check passed."""
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)
    regions = [osmium.region_of(p) for p in pbf_paths]
    print(f"Regions: {', '.join(regions)}", flush=True)

    result = BuildResult(meizan.load(meizan_path))
    extras = search_index.SearchExtras()
    water = search_index.RiverEndsOnWater(result.river_pieces)
    with contextlib.ExitStack() as stack:
        layer_files = {
            layer: stack.enter_context(open(tiles.layer_path(work_dir, layer), "w", encoding="utf-8"))
            for layer in tiles.LAYERS}
        for path in pbf_paths:
            region = osmium.region_of(path)
            process_region(path, work_dir, layer_files, result)
            # Features already used by the tiles are in seen_ids and are not added twice.
            water.begin_region()
            exported = osmium.extract_search_features(path, work_dir)
            extras.collect(exported, region, result.seen_ids, water)
            os.remove(exported)
            extras.prefecture_labels += [
                (name, point, region) for name, point in osmium.prefecture_label_points(path, work_dir)]

    extra_rows = extras.finish()
    boundary_counts = {level: len(items) for level, items in extras.boundaries.items()}
    print(f"Search-only rows: {len(extra_rows):,} (excluded place names {extras.excluded_places:,}, "
          f"boundaries {dict(sorted(boundary_counts.items()))}, "
          f"places added from boundaries {dict(sorted(extras.from_boundaries.items()))}, "
          f"shelters inside golf courses {extras.in_golf:,})")

    bridge_rows = search_index.bridge_search_rows(result.bridge_pieces)
    river_rows = search_index.river_search_rows(result.river_pieces, water)
    rows, merged = search_index.merge_near_rows(result.search_rows + extra_rows + river_rows)
    merged["bridge"] = len(result.bridge_pieces) - len(bridge_rows)
    merged["river"] += len(result.river_pieces) - len(river_rows)
    merged.update(extras.inside_area)
    rows.extend(bridge_rows)
    print("Duplicates merged: " + ", ".join(f"{kind} {merged[kind]:,}" for kind in search_index.KINDS))

    sizes = sum(os.path.getsize(tiles.layer_path(work_dir, layer)) for layer in tiles.LAYERS) / 1e6
    print(f"Intermediate files: {sizes:.1f} MB ("
          + ", ".join(f"{layer} {result.feature_counts[layer]:,}" for layer in tiles.LAYERS) + ")")

    passed = checks.check_features(result, regions)

    index_path = os.path.join(output_dir, "searchindex.sqlite")
    search_index.write(rows, regions, index_path)
    passed = checks.check_search_index(index_path, regions) and passed

    if not skip_tiles:
        mbtiles_path = os.path.join(output_dir, "mapdata.mbtiles")
        tiles.build_mbtiles(work_dir, mbtiles_path)
        passed = tiles.finalize_metadata(mbtiles_path) and passed
        print(f"Tileset: {mbtiles_path} ({os.path.getsize(mbtiles_path) / 1e6:.1f} MB)")
        passed = checks.check_tiles(mbtiles_path, result.sample_lines, result.sample_peak) and passed

    if not keep_work:
        for layer in tiles.LAYERS:
            os.remove(tiles.layer_path(work_dir, layer))
    return passed

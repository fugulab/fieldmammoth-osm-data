"""The search index: a SQLite table of named things and where they are.

Built from the same joined lines as the tiles, plus places, water bodies,
coastal features and mountain facilities that are not drawn on the map. The
app normalizes the user's query with exactly the same rules as search_key()
and matches it as a substring of `search_key`.
"""

import collections
import heapq
import itertools
import math
import os
import sqlite3
import unicodedata
from typing import NamedTuple, Optional

from . import ATTRIBUTION, LICENSE
from .geometry import (PolygonIndex, bounding_box, boxes_overlap, distances_km, grid_cell, grid_cells,
                       interior_point, km_apart, lines_apart_km, lines_near_km, longest_line_midpoint,
                       midpoint, point_in_rings, polygons_of)
from .osmium import read_features, source_id
from .tags import (ADMIN_LEVEL_MUNICIPALITY, ADMIN_LEVEL_PREFECTURE, ADMIN_LEVEL_WARD,
                   feature_name, is_excluded_place_name, parse_elevation, search_extra_kind)

SCHEMA_VERSION = "2"

KINDS = ("place", "river", "road", "bridge", "mountain", "water", "coast")

# Entries of the same kind, subkind and name whose points are closer than this
# are one feature mapped twice (two summit nodes, a dam as line and area, an
# island as node and area). Real duplicates were all within 100 m; beyond that,
# distinct same-named neighbors start to appear (adjacent town blocks in Kyoto
# share names 190-230 m apart).
SAME_PLACE_KM = 0.1
# Bridges are compared line to line, not point to point: dual carriageways give
# two parallel lines 10-40 m apart and long bridges are split into pieces. 50 m
# merges all of those while keeping a road bridge and the railway bridge next to it apart.
BRIDGE_SAME_KM = 0.05
# Rivers are compared line to line too. Braided channels and pieces cut at
# confluences touch a longer line of the same name (most within 1 m, the rest
# within 100 m). Beyond 100 m, unrelated streams that happen to share a common
# name ("一の沢川") start to merge.
RIVER_SAME_KM = 0.1
# Upper limit for joining a river across a reservoir (see RiverEndsOnWater).
# Real gaps at dams and weirs are 0.5-4.2 km. Above 10 km, river surfaces that
# continue for tens of kilometers start linking unrelated rivers.
RIVER_WATER_GAP_KM = 10.0
# Mountain huts inside a golf course are lightning shelters. Course outlines do
# not always enclose the building, so this margin counts as inside.
GOLF_MARGIN_KM = 0.05


class SearchRow(NamedTuple):
    name: str
    kind: str
    subkind: Optional[str]
    lon: float
    lat: float
    region: str
    length_km: Optional[float] = None
    elevation_m: Optional[int] = None
    municipality: Optional[str] = None


class RiverPiece(NamedTuple):
    """One joined river line, before pieces of the same river are merged."""
    name: str
    chain: list
    length_km: float
    region: str


class BridgePiece(NamedTuple):
    name: str
    line: list
    region: str


def make_row(name: str, kind: str, subkind: Optional[str], point: tuple, region: str,
             length_km: Optional[float] = None, elevation_m: Optional[float] = None,
             municipality: Optional[str] = None) -> SearchRow:
    """A row with its numbers rounded to the stored precision (1e-6 degrees is about 0.1 m)."""
    return SearchRow(name, kind, subkind, round(point[0], 6), round(point[1], 6), region,
                     None if length_km is None else round(length_km, 2),
                     None if elevation_m is None else round(elevation_m), municipality)


# ---------------------------------------------------------------- keys

def search_key(name: str) -> str:
    """Normalize a name for matching. The app must apply the same function to queries.

    - NFKC: full-width ASCII to half-width, half-width kana to full-width,
      compatibility characters such as ㎞ decomposed
    - katakana to hiragana, so a katakana name can be typed in hiragana
      (the long-vowel mark and middle dot are shared by both scripts and stay)
    - lowercase
    """
    result = []
    for char in unicodedata.normalize("NFKC", name):
        code = ord(char)
        if 0x30A1 <= code <= 0x30F6:      # ァ..ヶ -> ぁ..ゖ (including ヴ -> ゔ)
            char = chr(code - 0x60)
        elif code in (0x30FD, 0x30FE):    # ヽヾ -> ゝゞ
            char = chr(code - 0x60)
        result.append(char)
    return "".join(result).lower()


def row_search_key(row: SearchRow) -> str:
    """Key for a row. Places inside a municipality are keyed as municipality + name
    ("静岡市井川"), which is how addresses are written, so typing an address finds
    the place. Being a substring match, the bare place name still matches."""
    if row.kind == "place" and row.municipality:
        return search_key(row.municipality + row.name)
    return search_key(row.name)


# ---------------------------------------------------------------- rivers across reservoirs

class DisjointSets:
    """Union-find. Items that were never merged are sets of their own."""

    def __init__(self):
        self._parent: dict = {}

    def find(self, item):
        """The root of the set that contains `item`."""
        while item in self._parent:
            item = self._parent[item]
        return item

    def merge(self, item, other) -> None:
        """Merge the two sets. The root of the set containing `item` stays the root."""
        root, other_root = self.find(item), self.find(other)
        if root != other_root:
            self._parent[other_root] = root


class RiverEndsOnWater:
    """Which water areas (natural=water) each river line starts or ends in.

    Rivers are often not mapped through reservoirs, so one river becomes several
    lines, one per dam. When a line ends in a lake and a line of the same name
    starts from the same lake, river_search_rows joins them. Distance alone cannot
    decide this: reservoirs are hundreds of meters to kilometers long, the same
    range as the distance between unrelated streams sharing a common name.

    "In" means the end point is a vertex of the area (shared shore node) or lies
    inside it. Water areas that share a vertex (above and below a weir) are treated
    as one body. Areas arrive region by region, so only the lines added for the
    current region are checked.
    """
    CELL_DEG = 0.05

    def __init__(self, pieces: list):
        self._pieces = pieces
        self._indexed = 0                    # number of pieces whose ends are already indexed
        self._ends_by_cell = collections.defaultdict(list)    # cell -> [((piece index, side), point)]
        self._touching = collections.defaultdict(set)         # (piece index, side) -> area ids
        self._vertex_owner: dict = {}        # vertex of a touched area -> area id
        self._bodies = DisjointSets()        # areas that share a vertex

    def begin_region(self) -> None:
        """Index the end points of the lines added since the previous region."""
        self._ends_by_cell.clear()
        self._vertex_owner.clear()
        for index in range(self._indexed, len(self._pieces)):
            chain = self._pieces[index].chain
            for side, point in (("start", chain[0]), ("end", chain[-1])):
                self._ends_by_cell[grid_cell(*point, self.CELL_DEG)].append(((index, side), point))
        self._indexed = len(self._pieces)

    def add_water(self, water_id: str, polygons: list) -> None:
        vertices = {tuple(point) for rings in polygons for ring in rings for point in ring}
        if not vertices:
            return
        west, south, east, north = box = bounding_box(vertices)
        touched = False
        for cell in grid_cells(box, self.CELL_DEG):
            for end, (x, y) in self._ends_by_cell.get(cell, ()):
                if not (west <= x <= east and south <= y <= north):
                    continue
                if (x, y) in vertices or any(point_in_rings(x, y, rings) for rings in polygons):
                    self._touching[end].add(water_id)
                    touched = True
        if not touched:
            return
        # Shared vertices are only tracked for areas a river touches; tracking every
        # pond would be expensive.
        for vertex in vertices:
            self._bodies.merge(self._vertex_owner.setdefault(vertex, water_id), water_id)

    def bodies_at(self, piece_index: int, side: str) -> list:
        """The bodies of water the "start" or "end" of a piece lies in."""
        areas = self._touching.get((piece_index, side), ())
        return sorted({self._bodies.find(area) for area in areas})


def river_network_km(chains: list, water_links: list) -> float:
    """Length (km) along the river between the two farthest points of the joined lines.

    Lines connect where they share a vertex; water_links (index of a line ending in
    a lake, index of a line starting from it) are bridged with a straight segment.
    Side channels leave and rejoin the main stem, so measuring the longest shortest
    path gives the main stem length instead of the sum of all channels. Disconnected
    groups are measured separately and the longest is returned.
    """
    owners = collections.Counter(p for chain in chains for p in set(chain))
    graph = collections.defaultdict(list)
    for chain in chains:
        dists = distances_km(chain)
        last = 0
        for index in range(1, len(chain)):
            if index == len(chain) - 1 or owners[chain[index]] > 1:
                a, b = chain[last], chain[index]
                step = dists[index] - dists[last]
                graph[a].append((b, step))
                graph[b].append((a, step))
                last = index
    for i, j in water_links:
        a, b = chains[i][-1], chains[j][0]
        gap = km_apart(a, b)
        graph[a].append((b, gap))
        graph[b].append((a, gap))

    def distances_from(source):
        best = {source: 0.0}
        queue = [(0.0, source)]
        while queue:
            d, node = heapq.heappop(queue)
            if d > best[node]:
                continue
            for other, step in graph[node]:
                if d + step < best.get(other, math.inf):
                    best[other] = d + step
                    heapq.heappush(queue, (d + step, other))
        return best

    longest = 0.0
    seen = set()
    for chain in chains:
        if chain[0] in seen:
            continue
        # Two passes find the diameter of a tree: farthest from anywhere, then farthest from that.
        reached = distances_from(chain[0])
        seen.update(reached)
        far = max(reached, key=reached.get)
        longest = max(longest, *distances_from(far).values())
    return longest


def river_search_rows(pieces: list, water: RiverEndsOnWater) -> list:
    """One row per river, from a list of RiverPiece.

    A piece is absorbed by a longer piece of the same name within RIVER_SAME_KM;
    only pieces with no longer same-named neighbor start a row. Because a piece
    can only be absorbed by a longer one, chains of short fragments never link two
    distant rivers. Pieces joined through a reservoir are merged as well.

    The row's point and region come from the longest piece; its length is the
    network length from river_network_km, never less than the longest piece
    (a single line can follow the longer arm of a braided section).
    """
    by_name = collections.defaultdict(list)
    for index, piece in enumerate(pieces):
        by_name[piece.name].append(index)
    rows = []
    for name, indexes in by_name.items():
        indexes.sort(key=lambda index: -pieces[index].length_km)
        group = [pieces[index] for index in indexes]
        boxes = [bounding_box(piece.chain, RIVER_SAME_KM) for piece in group]

        # Merging always keeps the earlier, longer piece as the root.
        rivers = DisjointSets()
        for i, piece in enumerate(group):
            for j in range(i):
                if (boxes_overlap(boxes[i], boxes[j])
                        and lines_near_km(piece.chain, group[j].chain, RIVER_SAME_KM) <= RIVER_SAME_KM):
                    rivers.merge(j, i)
                    break

        starts_on = collections.defaultdict(list)
        for i, index in enumerate(indexes):
            for body in water.bodies_at(index, "start"):
                starts_on[body].append(i)
        water_links = [(i, j) for i, index in enumerate(indexes)
                       for body in water.bodies_at(index, "end")
                       for j in starts_on.get(body, ())
                       if j != i and km_apart(group[i].chain[-1], group[j].chain[0]) <= RIVER_WATER_GAP_KM]
        for i, j in water_links:
            rivers.merge(*sorted((rivers.find(i), rivers.find(j))))

        members_of = collections.defaultdict(list)
        for i in range(len(group)):
            members_of[rivers.find(i)].append(i)
        for root, members in members_of.items():
            longest = group[root]
            length_km = longest.length_km
            if len(members) > 1:
                position = {i: n for n, i in enumerate(members)}
                length_km = max(length_km, river_network_km(
                    [group[i].chain for i in members],
                    [(position[i], position[j]) for i, j in water_links if i in position]))
            rows.append(make_row(name, "river", None, midpoint(longest.chain), longest.region, length_km))
    return rows


# ---------------------------------------------------------------- merging duplicates

def bridge_search_rows(pieces: list) -> list:
    """One row per bridge, from a list of BridgePiece.

    Same-named lines within BRIDGE_SAME_KM of each other are one bridge. The row's
    point is the vertex closest to the centroid of all vertices, so it is always
    on the bridge.
    """
    by_name = collections.defaultdict(list)
    for piece in pieces:
        by_name[piece.name].append(piece)
    rows = []
    for name, group in by_name.items():
        boxes = [bounding_box(piece.line, BRIDGE_SAME_KM) for piece in group]
        bridges = DisjointSets()
        for i, j in itertools.combinations(range(len(group)), 2):
            if (boxes_overlap(boxes[i], boxes[j]) and bridges.find(i) != bridges.find(j)
                    and lines_apart_km(group[i].line, group[j].line) <= BRIDGE_SAME_KM):
                bridges.merge(i, j)
        members_of = collections.defaultdict(list)
        for i, piece in enumerate(group):
            members_of[bridges.find(i)].append(piece)
        for members in members_of.values():
            vertices = [point for piece in members for point in piece.line]
            cx = math.fsum(x for x, _ in vertices) / len(vertices)
            cy = math.fsum(y for _, y in vertices) / len(vertices)
            nearest = min(vertices, key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)
            rows.append(make_row(name, "bridge", None, nearest, members[0].region))
    return rows


def merge_near_rows(rows: list) -> tuple:
    """Collapse rows of the same kind, subkind and name closer than SAME_PLACE_KM.

    Keeps the longer row (rivers, roads), then the one with an elevation, then the
    one with a municipality. Roads of different grades stay separate. Bridges are
    handled by bridge_search_rows. Returns (kept rows, Counter of merged rows by kind).
    """
    def preference(index):
        row = rows[index]
        return (-(row.length_km or 0.0), row.elevation_m is None, row.municipality is None, index)

    kept_points = collections.defaultdict(list)
    keep = set()
    merged = collections.Counter()
    for index in sorted(range(len(rows)), key=preference):
        row = rows[index]
        key = (row.kind, row.subkind, row.name)
        if any(km_apart((row.lon, row.lat), done) < SAME_PLACE_KM for done in kept_points[key]):
            merged[row.kind] += 1
            continue
        kept_points[key].append((row.lon, row.lat))
        keep.add(index)
    return [row for index, row in enumerate(rows) if index in keep], merged


# ---------------------------------------------------------------- search-only features

class ExtraFeature(NamedTuple):
    name: str
    kind: str
    subkind: Optional[str]
    point: Optional[tuple]
    region: str
    elevation_m: Optional[float]
    is_area: bool


class SearchExtras:
    """Search-only features collected region by region.

    Assigning a municipality to a place needs every region's boundaries (a place
    near a regional edge may only have its full boundary in the neighboring
    extract), so rows are produced once at the end by finish().
    """

    def __init__(self):
        self.items = []                                   # [ExtraFeature]
        self.boundaries = collections.defaultdict(list)   # admin_level -> [(name, polygons, region)]
        self.prefecture_labels = []                       # [(name, point, region)]
        self.areas = collections.defaultdict(list)        # (kind, name) -> [polygons]
        self.golf = PolygonIndex()
        self.excluded_places = 0
        self.from_boundaries = collections.Counter()
        self.inside_area = collections.Counter()
        self.in_golf = 0

    def collect(self, path: str, region: str, seen_ids: set, water: RiverEndsOnWater) -> None:
        """Read one region's export. Water areas (named or not) are also passed to
        `water` to find rivers ending in them."""
        pending_lines = {}         # OSM id -> line; dropped again if the area of the same way follows
        for feature in read_features(path):
            osm_id = source_id(feature)
            props = feature["properties"]
            geometry = feature["geometry"]
            gtype = geometry["type"]
            if props.get("natural") == "water" and gtype in ("Polygon", "MultiPolygon"):
                water.add_water(osm_id, polygons_of(geometry))
            if props.get("leisure") == "golf_course" and gtype in ("Polygon", "MultiPolygon"):
                self.golf.add(osm_id, polygons_of(geometry))
                continue
            if osm_id in seen_ids:
                continue
            name = feature_name(props)
            if not name:
                continue

            if props.get("boundary") == "administrative" and gtype in ("Polygon", "MultiPolygon"):
                level = props.get("admin_level")
                if level in (ADMIN_LEVEL_PREFECTURE, ADMIN_LEVEL_MUNICIPALITY, ADMIN_LEVEL_WARD):
                    seen_ids.add(osm_id)
                    self.boundaries[level].append((name, polygons_of(geometry), region))
                continue

            kinds = search_extra_kind(props, gtype)
            if kinds is None:
                continue
            kind, subkind = kinds
            if kind == "place" and is_excluded_place_name(name):
                self.excluded_places += 1
                continue

            is_area = gtype in ("Polygon", "MultiPolygon")
            if gtype == "Point":
                point = tuple(geometry["coordinates"])
            elif is_area:
                pending_lines.pop(osm_id, None)
                polygons = polygons_of(geometry)
                point = interior_point(polygons)
                if kind != "place" and point is not None:
                    self.areas[(kind, name)].append(polygons)
            else:
                point = longest_line_midpoint(geometry)
            if point is None:
                continue
            item = ExtraFeature(name, kind, subkind, point, region,
                                parse_elevation(props.get("ele")) if kind == "mountain" else None, is_area)
            if gtype in ("LineString", "MultiLineString"):
                pending_lines[osm_id] = item
            else:
                seen_ids.add(osm_id)
                self.items.append(item)

        seen_ids.update(pending_lines)
        self.items.extend(pending_lines.values())

    def finish(self) -> list:
        """Rows for places (with municipality), prefectures and municipalities from
        boundaries, and the other search-only features."""
        municipalities = PolygonIndex()
        for name, polygons, _region in self.boundaries[ADMIN_LEVEL_MUNICIPALITY]:
            municipalities.add(name, polygons)

        rows = []

        prefecture_names = ({name for name, _, _ in self.boundaries[ADMIN_LEVEL_PREFECTURE]}
                            | {name for name, _, _ in self.prefecture_labels})

        # Place nodes. A place whose municipality is itself, or that is a prefecture
        # (Tokyo is mapped as a node), gets no municipality.
        place_points_by_name = collections.defaultdict(list)
        for item in self.items:
            if item.kind != "place":
                continue
            municipality = municipalities.name_at(*item.point)
            if municipality == item.name or item.name in prefecture_names:
                municipality = None
            rows.append(make_row(item.name, "place", None, item.point, item.region, municipality=municipality))
            place_points_by_name[item.name].append(item.point)

        # Prefectures have no node. Prefer the relation's label/admin_centre node,
        # which stays on land even where a boundary extends far out to sea, and fall
        # back to a point inside the boundary. Prefectures already present as a
        # place node are not added again.
        added_prefectures = set(place_points_by_name) & prefecture_names
        for name, point, region in self.prefecture_labels:
            if name in added_prefectures:
                continue
            added_prefectures.add(name)
            rows.append(make_row(name, "place", None, point, region))
            self.from_boundaries["4 (label node)"] += 1
        for name, polygons, region in self.boundaries[ADMIN_LEVEL_PREFECTURE]:
            if name in added_prefectures:
                continue
            added_prefectures.add(name)
            point = interior_point(polygons)
            if point is not None:
                rows.append(make_row(name, "place", None, point, region))
                self.from_boundaries[ADMIN_LEVEL_PREFECTURE] += 1

        # Municipalities and wards come from boundaries only when no place node of
        # the same name lies inside the boundary.
        for level in (ADMIN_LEVEL_MUNICIPALITY, ADMIN_LEVEL_WARD):
            for name, polygons, region in self.boundaries[level]:
                if is_excluded_place_name(name):
                    self.excluded_places += 1
                    continue
                if any(point_in_rings(x, y, rings)
                       for x, y in place_points_by_name.get(name, [])
                       for rings in polygons):
                    continue
                point = interior_point(polygons)
                if point is not None:
                    rows.append(make_row(name, "place", None, point, region))
                    self.from_boundaries[level] += 1

        # Other kinds. A node or line inside a same-named area of the same kind is the
        # same feature (an island's name node and its outline can be kilometers apart,
        # so point distance cannot catch it); only the area is kept.
        for item in self.items:
            if item.kind == "place":
                continue
            if item.subkind == "避難小屋" and self.golf.name_near(*item.point, GOLF_MARGIN_KM) is not None:
                self.in_golf += 1
                continue
            if not item.is_area and any(
                    point_in_rings(*item.point, rings)
                    for polygons in self.areas.get((item.kind, item.name), [])
                    for rings in polygons):
                self.inside_area[item.kind] += 1
                continue
            rows.append(make_row(item.name, item.kind, item.subkind, item.point, item.region,
                                 elevation_m=item.elevation_m))
        return rows


# ---------------------------------------------------------------- file

def write(rows: list, regions: list, path: str) -> None:
    """Write the index from scratch. Built under a temporary name and renamed at the
    end, so an interrupted run never leaves a half-written index."""
    tmp_path = path + ".tmp"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    conn = sqlite3.connect(tmp_path)
    try:
        conn.executescript("""
            CREATE TABLE search_items (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,          -- display name (same string as the tile label)
                search_key TEXT NOT NULL,    -- normalized key, see search_key()
                kind TEXT NOT NULL,          -- river / road / bridge / mountain / place / water / coast
                subkind TEXT,                -- mountain: 山頂/峠/鞍部/山小屋/避難小屋/登山口/展望台, road: 普通車/作業道/徒歩
                lon REAL NOT NULL,           -- representative point: middle of a line, the node itself, or a point inside an area
                lat REAL NOT NULL,
                region TEXT NOT NULL,        -- source extract, e.g. hokkaido
                length_km REAL,              -- rivers and roads only
                elevation_m INTEGER,         -- mountains and mountain facilities only
                municipality TEXT            -- places only: containing municipality (admin_level=7), empty for the municipality itself
            );
            CREATE INDEX search_items_by_key ON search_items(search_key);
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        conn.executemany(
            "INSERT INTO search_items"
            " (name, search_key, kind, subkind, lon, lat, region, length_km, elevation_m, municipality)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(row.name, row_search_key(row), row.kind, row.subkind, row.lon, row.lat, row.region,
              row.length_km, row.elevation_m, row.municipality) for row in rows],
        )
        conn.executemany("INSERT INTO metadata (key, value) VALUES (?, ?)", [
            # Regions are recorded so that a partial build is recognizable as such.
            ("regions", ",".join(regions)),
            ("attribution", ATTRIBUTION),
            ("license", LICENSE),
            ("schema_version", SCHEMA_VERSION),
        ])
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp_path, path)
    counts = collections.Counter(row.kind for row in rows)
    print(f"Search index: {path} ({os.path.getsize(path) / 1e6:.1f} MB, {len(rows):,} rows: "
          + ", ".join(f"{kind} {counts[kind]:,}" for kind in KINDS)
          + f"; regions: {', '.join(regions)})")

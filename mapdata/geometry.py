"""Small planar geometry helpers.

Coordinates are (longitude, latitude) pairs in degrees. Distances use an
equirectangular approximation (111 km per degree, longitude scaled by the
cosine of the latitude). That is accurate to well under 1% at the scales used
here (label spacing, de-duplication radii) and much faster than geodesics.
"""

import collections
import itertools
import math
from typing import Iterable, Iterator, Optional

KM_PER_DEGREE = 111.0
# Lower bound for one degree of longitude up to 50°N (71 km there). Used to widen
# bounding boxes by a distance: too wide only costs time, too narrow misses pairs.
MIN_KM_PER_DEGREE = 70.0


# ---------------------------------------------------------------- lines

def merge_segments(segments: list) -> list:
    """Join line pieces that share end points into longer chains.

    Only exact end-point matches are joined, so pieces that merely run close to
    each other are never connected.
    """
    chains = []
    used = [False] * len(segments)
    point_index = collections.defaultdict(list)
    for i, seg in enumerate(segments):
        point_index[tuple(seg[0])].append(i)
        point_index[tuple(seg[-1])].append(i)

    for i in range(len(segments)):
        if used[i]:
            continue
        used[i] = True
        chain = list(segments[i])
        for at_tail in (True, False):
            extended = True
            while extended:
                extended = False
                tip = tuple(chain[-1] if at_tail else chain[0])
                for j in point_index[tip]:
                    if used[j]:
                        continue
                    seg = list(segments[j])
                    if tuple(seg[-1]) == tip:
                        seg.reverse()
                    if tuple(seg[0]) != tip:
                        continue
                    used[j] = True
                    if at_tail:
                        chain.extend(seg[1:])
                    else:
                        chain = list(reversed(seg))[:-1] + chain
                    extended = True
                    break
        chains.append(chain)
    return chains


def distances_km(coords: list) -> list:
    """Cumulative distance (km) from the first vertex to every vertex."""
    result = [0.0]
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        dx = (x2 - x1) * KM_PER_DEGREE * math.cos(math.radians((y1 + y2) / 2))
        dy = (y2 - y1) * KM_PER_DEGREE
        result.append(result[-1] + math.hypot(dx, dy))
    return result


def km_apart(a: tuple, b: tuple) -> float:
    """Straight-line distance (km) between two points."""
    dx = (b[0] - a[0]) * KM_PER_DEGREE * math.cos(math.radians((a[1] + b[1]) / 2))
    dy = (b[1] - a[1]) * KM_PER_DEGREE
    return math.hypot(dx, dy)


def point_at(coords: list, dists: list, target: float) -> tuple:
    """The point `target` km along the line (linear interpolation between vertices)."""
    for i in range(1, len(dists)):
        if dists[i] >= target:
            span = dists[i] - dists[i - 1]
            t = (target - dists[i - 1]) / span if span > 0 else 0
            x = coords[i - 1][0] + (coords[i][0] - coords[i - 1][0]) * t
            y = coords[i - 1][1] + (coords[i][1] - coords[i - 1][1]) * t
            return (x, y)
    return tuple(coords[-1])


def midpoint(coords: list) -> tuple:
    """The point halfway along the line."""
    dists = distances_km(coords)
    return point_at(coords, dists, dists[-1] / 2)


def longest_line_midpoint(geometry: dict) -> Optional[tuple]:
    """Representative point of a (multi)line feature: halfway along its longest part."""
    coords = geometry.get("coordinates") or []
    lines = [coords] if geometry["type"] == "LineString" else coords
    lines = [line for line in lines if len(line) >= 2]
    if not lines:
        return None
    return midpoint(max(lines, key=lambda line: distances_km(line)[-1]))


def km_point_to_segment(p: tuple, a: tuple, b: tuple) -> float:
    """Shortest distance (km) from point p to segment a-b. Meant for short distances."""
    scale_x = KM_PER_DEGREE * math.cos(math.radians(p[1]))
    px, py = p[0] * scale_x, p[1] * KM_PER_DEGREE
    ax, ay = a[0] * scale_x, a[1] * KM_PER_DEGREE
    bx, by = b[0] * scale_x, b[1] * KM_PER_DEGREE
    dx, dy = bx - ax, by - ay
    span = dx * dx + dy * dy
    t = 0.0 if span == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / span))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def lines_apart_km(a: list, b: list) -> float:
    """Distance (km) between the closest parts of two lines (vertex-to-segment, both ways)."""
    best = math.inf
    for one, other in ((a, b), (b, a)):
        segments = list(zip(other, other[1:])) or [(other[0], other[0])]
        for p in one:
            for s, e in segments:
                best = min(best, km_point_to_segment(p, s, e))
    return best


def bounding_box(points: Iterable, margin_km: float = 0.0) -> tuple:
    """(west, south, east, north) of the points, widened by at least `margin_km`."""
    xs, ys = zip(*points)
    margin = margin_km / MIN_KM_PER_DEGREE
    return min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin


def boxes_overlap(a: tuple, b: tuple) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def grid_cell(x: float, y: float, cell_deg: float) -> tuple:
    return math.floor(x / cell_deg), math.floor(y / cell_deg)


def grid_cells(box: tuple, cell_deg: float) -> Iterator[tuple]:
    """Every grid cell that a bounding box touches."""
    west, south, east, north = box
    first_x, first_y = grid_cell(west, south, cell_deg)
    last_x, last_y = grid_cell(east, north, cell_deg)
    return itertools.product(range(first_x, last_x + 1), range(first_y, last_y + 1))


def lines_near_km(a: list, b: list, limit: float) -> float:
    """Like lines_apart_km, but only measures segments within `limit` km of the other
    line's bounding box. Anything farther away is reported as infinity, which keeps
    long rivers cheap to compare."""
    def clipped(line, other):
        box = bounding_box(other, limit)
        return [segment for segment in zip(line, line[1:]) if boxes_overlap(bounding_box(segment), box)]

    near_a, near_b = clipped(a, b), clipped(b, a)
    best = math.inf
    for segments, others in ((near_a, near_b), (near_b, near_a)):
        for p in {p for segment in segments for p in segment}:
            for s, e in others:
                best = min(best, km_point_to_segment(p, s, e))
    return best


# ---------------------------------------------------------------- polygons

def polygons_of(geometry: dict) -> list:
    """Normalize Polygon / MultiPolygon into a list of polygons (each a list of rings)."""
    if geometry["type"] == "Polygon":
        return [geometry["coordinates"]]
    if geometry["type"] == "MultiPolygon":
        return geometry["coordinates"]
    return []


def ring_area_and_centroid(ring: list) -> tuple:
    """(unsigned area in square degrees, centroid) of a ring.

    Coordinates are taken relative to the first vertex. With absolute coordinates
    the terms of the sums are about 10^4 while the area of a pond is 10^-8, and the
    rounding errors move the centroid out of the pond. A ring without an area has
    its first vertex as centroid.
    """
    x0, y0 = ring[0]
    area2 = cx = cy = 0.0
    points = [(x - x0, y - y0) for x, y in ring]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        cross = x1 * y2 - x2 * y1
        area2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if area2 == 0:
        return 0.0, (x0, y0)
    return abs(area2) / 2, (x0 + cx / (3 * area2), y0 + cy / (3 * area2))


def point_in_rings(x: float, y: float, rings: list) -> bool:
    """Even-odd point-in-polygon test over the outer ring and its holes."""
    inside = False
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                inside = not inside
    return inside


def interior_point(polygons: list) -> Optional[tuple]:
    """A representative point inside the largest polygon, or None without a polygon.

    Uses the centroid. For shapes whose centroid falls outside (crescent-shaped
    lakes, towns wrapped around a bay), takes the middle of the longest inside span
    along the centroid's latitude instead, so that a search result never lands on a
    lake shore or in the neighboring town.
    """
    polygons = [rings for rings in polygons if rings and len(rings[0]) >= 4]
    if not polygons:
        return None
    rings = max(polygons, key=lambda rings: ring_area_and_centroid(rings[0])[0])
    _, (cx, cy) = ring_area_and_centroid(rings[0])
    if point_in_rings(cx, cy, rings):
        return (cx, cy)
    crossings = sorted(
        x1 + (cy - y1) * (x2 - x1) / (y2 - y1)
        for ring in rings for (x1, y1), (x2, y2) in zip(ring, ring[1:])
        if (y1 > cy) != (y2 > cy))
    spans = [(b - a, (a + b) / 2) for a, b in zip(crossings[0::2], crossings[1::2])]
    if not spans:      # only when the polygon has no area
        return (cx, cy)
    return (max(spans)[1], cy)


def representative_point(geometry: dict) -> Optional[list]:
    """One point for a feature of any geometry type.

    Points are returned as-is. For lines and areas, the middle vertex of the first
    ring/part is used. This is only meant for features that are normally points
    (peaks) but were occasionally mapped as ways; real areas use interior_point.
    """
    coords = geometry.get("coordinates")
    if not coords:
        return None
    if geometry["type"] == "Point":
        return coords
    while isinstance(coords[0], list) and isinstance(coords[0][0], list):
        coords = coords[0]
    if not isinstance(coords[0], list):
        return None
    return coords[len(coords) // 2]


class PolygonIndex:
    """Named polygons with a fast "which polygon contains this point?" lookup.

    Japan has about 1,700 municipalities and millions of boundary edges, so the
    lookup is two-staged: bounding boxes are bucketed into a coarse grid to find
    candidates, and each candidate's edges are pre-sorted into latitude bands so
    the crossing test only looks at the band the point falls into.
    """
    CELL_DEG = 0.5
    BAND_DEG = 0.02

    def __init__(self):
        self.entries = []          # (name, (west, south, east, north), {band: [edge, ...]})
        self.cells = collections.defaultdict(list)

    def add(self, name: str, polygons: list) -> None:
        bands = collections.defaultdict(list)
        points = [point for rings in polygons for ring in rings for point in ring]
        for rings in polygons:
            for ring in rings:
                for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
                    low, high = sorted((y1, y2))
                    for band in range(math.floor(low / self.BAND_DEG),
                                      math.floor(high / self.BAND_DEG) + 1):
                        bands[band].append((x1, y1, x2, y2))
        if not points:
            return
        box = bounding_box(points)
        for cell in grid_cells(box, self.CELL_DEG):
            self.cells[cell].append(len(self.entries))
        self.entries.append((name, box, bands))

    def contains(self, index: int, x: float, y: float) -> bool:
        _, (west, south, east, north), bands = self.entries[index]
        if not (west <= x <= east and south <= y <= north):
            return False
        inside = False
        for x1, y1, x2, y2 in bands.get(math.floor(y / self.BAND_DEG), ()):
            if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                inside = not inside
        return inside

    def name_at(self, x: float, y: float) -> Optional[str]:
        """Name of the polygon containing the point, or None (offshore islet, boundary gap)."""
        for index in self.cells.get(grid_cell(x, y, self.CELL_DEG), ()):
            if self.contains(index, x, y):
                return self.entries[index][0]
        return None

    def name_near(self, x: float, y: float, km: float) -> Optional[str]:
        """Name of a polygon containing the point or any of 8 points `km` away from it."""
        dy = km / KM_PER_DEGREE
        dx = dy / math.cos(math.radians(y))
        for ox, oy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1),
                       (0.7, 0.7), (0.7, -0.7), (-0.7, 0.7), (-0.7, -0.7)):
            name = self.name_at(x + ox * dx, y + oy * dy)
            if name is not None:
                return name
        return None

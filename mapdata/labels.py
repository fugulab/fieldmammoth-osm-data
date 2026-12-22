"""Where labels go, from which zoom they appear, and which label wins a collision.

Rendering zooms used below: z5 is all of Japan, z8 fits Hokkaido, z10 a
municipality, z12 a valley, z14 is the most detailed tile level.

The app switches label bands at integer camera zooms (x.00), while the GSI
(Geospatial Information Authority of Japan) raster base maps change level at
x.32. Every threshold here is therefore reached slightly before the base map
changes, which keeps names from popping in after the map detail does.
"""

import math
from typing import Optional

from .geometry import km_apart, point_at

TILE_MINZOOM = 5
TILE_MAXZOOM = 14

# Minimum zoom by line length (km), longest first.
RIVER_LENGTH_TO_MINZOOM = [
    (60.0, TILE_MINZOOM),
    (30.0, 7),
    (15.0, 9),
    (8.0, 10),
    (3.0, 11),
    (1.0, 12),
    (0.0, 13),
]
# Roads follow the river curve so that a 3 km stream and the 3 km track along it
# appear together, but never before z9: overview maps do not need forest roads.
# Grade (car / track) is not used as importance; it mostly reflects how
# thoroughly a road was tagged.
ROAD_LENGTH_TO_MINZOOM = [
    (15.0, 9),
    (8.0, 10),
    (3.0, 11),
    (1.0, 12),
    (0.0, 13),
]
# Bridges are points and appear only close in. z13 is still readable in cities.
BRIDGE_MINZOOM = 13

# Peaks: the higher, the earlier. Thresholds come from label density per tile
# measured on the whole of Japan; 2,500 m and 2,000 m are separate levels because
# merging them puts over 200 labels on a single Northern Alps tile.
MOUNTAIN_ELEVATION_TO_MINZOOM = [
    (3000.0, 6),    # about 40 peaks in Japan
    (2500.0, 7),
    (2000.0, 8),
    (1500.0, 9),
    (1000.0, 10),
    (500.0, 11),
    (0.0, 12),      # also used when the elevation is unknown
]
# Passes and saddles do not get more important with height: they are places a
# road or trail crosses. One level for all.
PASS_MINZOOM = 12

# Famous-mountain lists (日本百名山 = 100 Famous Japanese Mountains, plus the 200
# and 300 lists). Tier 1/2/3 = 100/200/300 list. Only the 100 list appears one
# level earlier than its elevation would give; every tier wins collisions
# against unlisted peaks, in tier order and then by elevation.
MEIZAN_ZOOM_BOOST = {1: 1, 2: 0, 3: 0}
MEIZAN_MINZOOM_FLOOR = 6
MEIZAN_PRIORITY_BONUS = {1: 3000, 2: 2000, 3: 1000}

# Zooms up to this count as "overview" for the self-checks.
WIDE_VIEW_MAXZOOM = 7
# Rivers shorter than this must never appear in the overview.
WIDE_VIEW_MIN_KM = 20.0

# ---------------------------------------------------------------- label anchors
# Names are not drawn along lines. They sit on precomputed anchor points, so a
# name only shows when one of its anchors is on screen. With anchors every 4 km
# alone, more than half of the z14 tiles crossed by a river had the line but no
# name. Anchors are therefore placed at three densities:
#   - one at the midpoint, from the line's own minzoom (the overview label)
#   - about every 4 km, from z13
#   - about every 1 km, in the z14 tiles. These are split into two bands:
#     every other one is shown from camera z14 (about 2 km apart in practice),
#     the rest from z15. Showing all of them at z14 repeats a name 3-4 times on
#     one screen.
# The band is encoded in the thousands digit of the `優先度` (priority)
# attribute, so no extra attribute is needed: 0-999 coarse anchors,
# 1000-1999 fine anchors shown from z14, 2000-2999 fine anchors shown from z15.
# Both fine bands sort after every coarse anchor, so they never displace the
# main label when zoomed out.
LABEL_INTERVAL_KM = 4.0
FINE_LABEL_INTERVAL_KM = 1.0
MIN_LABEL_LENGTH_KM = 0.4       # shorter pieces get no label
ANGLE_WINDOW_KM = 0.6           # label angle follows the general direction over +-0.6 km
DETAIL_LABEL_MINZOOM = 13
FINE_LABEL_MINZOOM = 14
FINE_LABEL_MIN_GAP_KM = 0.35    # skip anchors this close to an existing one of the same name
# Minimum straight-line gap between anchors visible at camera z14. Measured in a
# straight line, not along the line: on a switchback road two anchors 1 km apart
# along the road can be 250 m apart on screen. Candidates that are too close are
# moved to the z15 band instead of being dropped.
MEDIUM_LABEL_MIN_GAP_KM = 1.0
MEDIUM_LABEL_PRIORITY_OFFSET = 1000
FINE_LABEL_PRIORITY_OFFSET = 2000


def minzoom_for(value: float, table: list) -> int:
    return next(z for limit, z in table if value >= limit)


def label_angle(coords: list, dists: list, target: float) -> float:
    """Label rotation in degrees at `target` km, following the smoothed direction."""
    a = point_at(coords, dists, max(0.0, target - ANGLE_WINDOW_KM))
    b = point_at(coords, dists, min(dists[-1], target + ANGLE_WINDOW_KM))
    dx = (b[0] - a[0]) * math.cos(math.radians((a[1] + b[1]) / 2))
    dy = b[1] - a[1]
    angle = -math.degrees(math.atan2(dy, dx))
    while angle > 90:
        angle -= 180
    while angle <= -90:
        angle += 180
    return round(angle, 1)


def label_points(chain: list, dists: list, pool: dict) -> list:
    """Anchors for one line: [(point, angle, minzoom, priority band offset), ...].

    `pool` holds the anchors already placed for the same name. The caller shares
    it across all lines with that name (a river split at a confluence or at a
    change of waterway type), so the spacing rules apply across those lines too.
    """
    total = dists[-1]
    if total < MIN_LABEL_LENGTH_KM:
        return []

    all_points = pool.setdefault("all", [])    # every anchor placed so far
    z14_points = pool.setdefault("z14", [])    # those visible at camera z14

    def too_close(coords: tuple, points: list, gap: float) -> bool:
        return any(km_apart(coords, done) < gap for done in points)

    # Midpoint: the overview label. Always placed for the first line of a name;
    # skipped when another line of the same name already has an anchor nearby.
    mid = point_at(chain, dists, total / 2)
    result = []
    if not too_close(mid, all_points, FINE_LABEL_MIN_GAP_KM):
        result.append((mid, label_angle(chain, dists, total / 2), 0, 0))
        all_points.append(mid)
        z14_points.append(mid)

    coarse = int(total / LABEL_INTERVAL_KM)
    if coarse > 1:
        for k in range(coarse):
            target = total * (k + 0.5) / coarse
            coords = point_at(chain, dists, target)
            # With an odd count, the middle one coincides with the midpoint and is skipped here.
            if too_close(coords, all_points, FINE_LABEL_MIN_GAP_KM):
                continue
            result.append((coords, label_angle(chain, dists, target),
                           DETAIL_LABEL_MINZOOM, 0))
            all_points.append(coords)
            z14_points.append(coords)

    fine = int(total / FINE_LABEL_INTERVAL_KM)
    for k in range(fine):
        target = total * (k + 0.5) / fine
        coords = point_at(chain, dists, target)
        if too_close(coords, all_points, FINE_LABEL_MIN_GAP_KM):
            continue
        # The band is chosen by the grid index k, not by the position after
        # skipping, so the z14 band keeps its ~2 km rhythm.
        if k % 2 == 0 and not too_close(coords, z14_points, MEDIUM_LABEL_MIN_GAP_KM):
            band = MEDIUM_LABEL_PRIORITY_OFFSET
            z14_points.append(coords)
        else:
            band = FINE_LABEL_PRIORITY_OFFSET
        result.append((coords, label_angle(chain, dists, target),
                       FINE_LABEL_MINZOOM, band))
        all_points.append(coords)
    return result


def label_priority(length_km: float) -> int:
    """Collision priority for river and road labels (smaller wins).

    Longer lines get smaller values, so a major river wins over a side stream
    next to it. Always below
    MEDIUM_LABEL_PRIORITY_OFFSET, so the band digit stays unambiguous.
    """
    return min(MEDIUM_LABEL_PRIORITY_OFFSET - 1, max(0, 1000 - int(length_km * 10)))


def mountain_minzoom(kind: str, elevation_m: Optional[float], meizan_tier: Optional[int] = None) -> int:
    if kind in ("峠", "鞍部"):
        return PASS_MINZOOM
    if elevation_m is None:
        zoom = MOUNTAIN_ELEVATION_TO_MINZOOM[-1][1]
    else:
        # A few "peaks" are below sea level.
        zoom = minzoom_for(max(0.0, elevation_m), MOUNTAIN_ELEVATION_TO_MINZOOM)
    if meizan_tier is not None:
        zoom = max(MEIZAN_MINZOOM_FLOOR, zoom - MEIZAN_ZOOM_BOOST[meizan_tier])
    return zoom


def mountain_priority(elevation_m: Optional[float], meizan_tier: Optional[int] = None) -> int:
    """Collision priority for peaks (smaller wins). Listed mountains get negative
    values, which still sort first."""
    if elevation_m is None:
        priority = 1000
    else:
        priority = max(0, 1000 - int(max(0.0, elevation_m) / 4))
    if meizan_tier is not None:
        priority -= MEIZAN_PRIORITY_BONUS[meizan_tier]
    return priority


def wide_view_mountain_limit() -> float:
    """Lowest elevation allowed to appear at overview zooms, derived from the table."""
    return min(limit for limit, zoom in MOUNTAIN_ELEVATION_TO_MINZOOM if zoom <= WIDE_VIEW_MAXZOOM)

"""Self-checks run after every build.

A broken build usually still looks plausible: the file size is reasonable and
the map draws, while a whole region or every small stream is missing. These
checks look for such holes by name, and re-open the finished files the app
actually reads. Any failure makes the build exit non-zero.

The sample features are well-known, stable OSM objects. The detailed samples
(a river basin, its side streams, forest roads and peaks) are in the upper Oi
river basin (the Sumata river and the southern Akaishi Mountains) in Shizuoka.
"""

import collections
import sqlite3
from typing import Iterable, Optional

from .fetch import REGIONS as ALL_REGIONS
from .geometry import km_apart
from .labels import (FINE_LABEL_PRIORITY_OFFSET, TILE_MAXZOOM, WIDE_VIEW_MAXZOOM, WIDE_VIEW_MIN_KM,
                     wide_view_mountain_limit)
from .search_index import KINDS, SCHEMA_VERSION, search_key
from .tags import is_excluded_place_name
from .tiles import decode_tile, tile_xy

# One major river and one mountain unique to each region.
LANDMARK_RIVERS = {
    "石狩川": "hokkaido", "北上川": "tohoku", "利根川": "kanto", "信濃川": "chubu",
    "淀川": "kansai", "太田川": "chugoku", "吉野川": "shikoku", "筑後川": "kyushu",
}
LANDMARK_MOUNTAINS = {
    "hokkaido": ["幌尻岳", "羊蹄山"],
    "tohoku": ["岩木山"],
    "kanto": ["日光白根山"],
    "chubu": ["富士山"],
    "kansai": ["八経ヶ岳"],
    "chugoku": ["蒜山"],
    "shikoku": ["三嶺"],
    "kyushu": ["宮之浦岳"],
}
# Detailed samples: side streams, forest roads and peaks of one basin, checked
# when its region is built. Search samples must have a row inside LOCAL_BOUNDS.
LOCAL_REGION = "chubu"
LOCAL_BOUNDS = (138.0, 35.1, 138.3, 35.5)      # west, south, east, north
LOCAL_RIVERS = ["寸又川", "西俣川", "栗代川", "逆河内"]
LOCAL_ROADS = ["日向（日向）林道", "栗代（栗代）林道"]
LOCAL_MOUNTAINS = ["聖岳", "光岳", "上河内岳"]
# Famous-mountain matching, one per path: by wikidata id (100 list), by wikidata
# id (200 list), and via MAIN_PEAKS (a massif mapped to its main summit).
MEIZAN_SAMPLE_REGION = "hokkaido"
MEIZAN_SAMPLES = {"幌尻岳": 1, "カムイエクウチカウシ山": 2, "旭岳": 1}

# Label anchor coverage in the finished z14 tiles (see labels.py). Of the tiles a
# line crosses, at least this share must also contain one of its anchors.
TILE_SAMPLE_LINES = ("寸又川", "日向（日向）林道")
TILE_SAMPLE_MOUNTAIN = "カムイエクウチカウシ山"
LABEL_TILE_COVERAGE_MIN = 0.8
# At camera z14 only half of the fine anchors (about 2 km apart) are shown, which
# cannot reach 80% of 1.7 km tiles; a z14 screen spans about 2 x 2 tiles, so one
# empty tile still leaves a label on screen.
MEDIUM_LABEL_TILE_COVERAGE_MIN = 0.5
SAMPLE_TILE_LIMIT = 60

# Search index samples (LOCAL_REGION, inside LOCAL_BOUNDS).
SEARCH_SAMPLES = [
    ("寸又川", "river"), ("西俣川", "river"),
    ("日向（日向）林道", "road"), ("聖岳", "mountain"),
    ("井川", "place"), ("畑薙第一ダム", "water"), ("畑薙湖", "water"), ("井川ダム", "water"),
]
SEARCH_SINGLE_RIVER = ("寸又川", 40.0)          # braided pieces merged into one row of at least this length
SEARCH_MUNICIPALITY = ("井川", "静岡市")         # place -> containing municipality
SEARCH_ADDRESS_QUERY = ("静岡市井川", "井川", "静岡市")   # address-style query finds the place
SEARCH_HIRAGANA = ("うそっこ", "ウソッコ沢")              # katakana names match hiragana queries
# amenity=shelter without shelter_type, named 避難小屋 (tags.SHELTER_UNTYPED_HUT_NAME).
SEARCH_UNTYPED_SHELTER = ("小松原避難小屋", "chubu")
# A river cut by two reservoirs; joined, it must be at least this long (official length 168 km).
SEARCH_DAM_RIVER = ("大井川", "chubu", 150.0)
# Rows of the same kind, subkind and name closer than this are leftover duplicates.
SEARCH_DUPLICATE_KM = 0.01
PREFECTURES = """
    北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県
    東京都 神奈川県 新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県
    滋賀県 京都府 大阪府 兵庫県 奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県
    香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 熊本県 大分県 宮崎県 鹿児島県 沖縄県
""".split()

# Unicode blocks whose characters are expected in labels. Anything else is
# reported, so that someone looks at it before it ships as an empty box.
EXPECTED_CHARACTERS = [
    (0x0000, 0x017F),      # Latin, with the macrons of romanized Japanese (ō)
    (0x2000, 0x206F),      # punctuation
    (0x2100, 0x21FF),      # letterlike symbols, Roman numerals (Ⅱ), arrows
    (0x2460, 0x26FF),      # enclosed numbers (①), geometric shapes, symbols (♡)
    (0x2E80, 0x33FF),      # CJK radicals and punctuation, kana, enclosed and squared forms
    (0x3400, 0x9FFF),      # CJK ideographs, with extension A
    (0xAC00, 0xD7A3),      # Hangul
    (0xF900, 0xFAFF),      # compatibility ideographs (﨑)
    (0xFE30, 0xFE4F),      # vertical punctuation
    (0xFF00, 0xFFEF),      # full-width and half-width forms
    (0x20000, 0x3FFFF),    # rarer CJK ideographs (𠮷)
]


def _unexpected_characters(names: Iterable) -> dict:
    """Character outside EXPECTED_CHARACTERS -> the names that contain it."""
    found = collections.defaultdict(list)
    for name in sorted(names):
        for char in set(name):
            if not any(low <= ord(char) <= high for low, high in EXPECTED_CHARACTERS):
                found[char].append(name)
    return found


def _report(problems: list, passed: list) -> bool:
    """Print the outcome of one group of checks: what went wrong, or else what was confirmed."""
    for line in problems or passed:
        print(f"{'FAIL' if problems else 'OK'}: {line}")
    return not problems


# ---------------------------------------------------------------- features

def check_features(result, regions: list) -> bool:
    """Holes by region, sample features, and what appears at overview zooms.

    `result` is a build.BuildResult.
    """
    problems = []

    all_labels = result.found_names.union(*result.found_mountains.values())
    unexpected = _unexpected_characters(all_labels)
    if unexpected:
        worst = ", ".join(f"{char!r} (U+{ord(char):04X}) in {' / '.join(names[:3])}"
                          for char, names in sorted(unexpected.items())[:5])
        problems.append(f"{len(unexpected)} unexpected character(s) in labels: {worst}")

    for kind in ("rivers", "mountains"):
        empty = [r for r in regions if result.region_counts.get(r, {}).get(kind, 0) == 0]
        if empty:
            problems.append(f"no {kind} in: {', '.join(empty)}")

    missing = [f"{n} ({r})" for r in regions for n in LANDMARK_MOUNTAINS.get(r, [])
               if n not in result.found_mountains.get(r, set())]
    if missing:
        problems.append(f"landmark mountains missing: {', '.join(missing)}")
    missing = [f"{n} ({r})" for n, r in LANDMARK_RIVERS.items()
               if r in regions and n not in result.found_names]
    if missing:
        problems.append(f"landmark rivers missing: {', '.join(missing)}")

    if LOCAL_REGION in regions:
        missing = [n for n in LOCAL_RIVERS + LOCAL_ROADS if n not in result.found_names]
        missing += [n for n in LOCAL_MOUNTAINS if n not in result.found_mountains.get(LOCAL_REGION, set())]
        if missing:
            problems.append(f"local samples missing: {', '.join(missing)}")

    meizan = result.meizan
    unmatched = meizan.unmatched()
    # With only some regions built, mountains in the other regions are expected to be unmatched.
    if set(regions) == set(ALL_REGIONS) and unmatched:
        listed = ", ".join(f"{n} ({t})" for t, n in unmatched[:8])
        problems.append(f"{len(unmatched)} listed mountain(s) not matched to an OSM peak: {listed} "
                        "(for a massif, add its main summit to meizan.MAIN_PEAKS)")
    if MEIZAN_SAMPLE_REGION in regions:
        matched_names = {name for name, _ in meizan.matched.values()}
        for name, tier in MEIZAN_SAMPLES.items():
            if name not in matched_names:
                problems.append(f"{name} not matched as a listed mountain (tier {tier})")

    limit = wide_view_mountain_limit()
    low = sorted((m or 0.0, n) for n, m in result.wide_mountains if (m or 0.0) < limit)
    if low:
        worst = ", ".join(f"{n} ({m:.0f} m)" for m, n in low[:5])
        problems.append(f"{len(low)} low peak(s) at overview zooms: {worst} "
                        "(check ele parsing and MOUNTAIN_ELEVATION_TO_MINZOOM)")

    strays = sorted((km, name) for name, km in result.wide_rivers if km < WIDE_VIEW_MIN_KM)
    if strays:
        worst = ", ".join(f"{name} ({km:.1f} km)" for km, name in strays[:5])
        problems.append(f"{len(strays)} short river(s) at overview zooms: {worst} "
                        "(lengths must be measured per joined line, never summed per name)")

    tiers = collections.Counter(meizan.members[qid]["格"] for qid in meizan.matched)
    lengths = [km for _, km in result.wide_rivers]
    peaks = [m for _, m in result.wide_mountains]
    return _report(problems, [
        "every region has rivers and peaks; landmark and local samples present",
        f"{len(all_labels):,} labels contain only expected characters",
        f"matched {len(meizan.matched)} listed mountains to OSM peaks "
        f"(100 list: {tiers[1]}, 200 list: {tiers[2]}, 300 list: {tiers[3]})",
        f"{len(lengths)} rivers at z{WIDE_VIEW_MAXZOOM} and below, {min(lengths, default=0):.0f}-"
        f"{max(lengths, default=0):.0f} km, all >= {WIDE_VIEW_MIN_KM:.0f} km",
        f"{len(peaks)} unlisted peaks at z{WIDE_VIEW_MAXZOOM} and below, all >= {limit:.0f} m",
    ])


# ---------------------------------------------------------------- search index

def check_search_index(path: str, regions: Optional[list] = None) -> bool:
    """Re-open the written index and check names, coordinates and keys.

    Without `regions`, the regions recorded in the index metadata are used, after
    confirming that they match the rows (an empty metadata table would otherwise
    skip every region-specific check and pass).
    """
    problems = []
    counts: dict = {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as error:
        return _report([f"cannot open search index {path}: {error}"], [])
    try:
        stored = dict(conn.execute("SELECT key, value FROM metadata"))
        stored_regions = [r for r in (stored.get("regions") or "").split(",") if r]
        actual = {r for (r,) in conn.execute("SELECT DISTINCT region FROM search_items")}
        if set(stored_regions) != actual:
            problems.append(f"metadata regions ({stored.get('regions') or 'empty'}) "
                            f"do not match the rows ({','.join(sorted(actual)) or 'empty'})")
        if regions is None:
            regions = stored_regions
        elif set(stored_regions) != set(regions):
            problems.append(f"metadata regions ({stored.get('regions') or 'empty'}) "
                            f"do not match the processed regions ({','.join(regions)})")
        if stored.get("schema_version") != SCHEMA_VERSION:
            problems.append(f"schema_version is {stored.get('schema_version')}, expected {SCHEMA_VERSION}")

        counts = dict(conn.execute("SELECT kind, COUNT(*) FROM search_items GROUP BY kind"))
        empty = [k for k in KINDS if not counts.get(k)]
        if empty:
            problems.append(f"no rows of kind: {', '.join(empty)}")

        leaked = [name for (name,) in conn.execute("SELECT name FROM search_items WHERE kind = 'place'")
                  if is_excluded_place_name(name)]
        if leaked:
            problems.append(f"{len(leaked)} excluded place name(s) present: {', '.join(leaked[:5])}")

        near = collections.Counter()
        by_key = collections.defaultdict(list)
        for kind, subkind, name, lon, lat in conn.execute(
                "SELECT kind, subkind, name, lon, lat FROM search_items"):
            points = by_key[(kind, subkind, name)]
            if any(km_apart((lon, lat), done) < SEARCH_DUPLICATE_KM for done in points):
                near[kind] += 1
            points.append((lon, lat))
        if near:
            problems.append(f"same-name rows within {SEARCH_DUPLICATE_KM * 1000:.0f} m: "
                            + ", ".join(f"{k} {n}" for k, n in near.items()))

        if set(regions) == set(ALL_REGIONS):
            places = {name for (name,) in conn.execute("SELECT name FROM search_items WHERE kind = 'place'")}
            missing = [p for p in PREFECTURES if p not in places]
            if missing:
                problems.append(f"prefectures missing: {', '.join(missing)}")

        name, region, min_km = SEARCH_DAM_RIVER
        if region in regions:
            longest = conn.execute(
                "SELECT MAX(length_km) FROM search_items WHERE name = ? AND kind = 'river' AND region = ?",
                (name, region)).fetchone()[0] or 0.0
            if longest < min_km:
                problems.append(f"{name} ({region}) is {longest} km long; joined across its reservoirs "
                                f"it should be at least {min_km:.0f} km")

        if LOCAL_REGION in regions:
            problems += _check_local_samples(conn)
    except sqlite3.Error as error:
        problems.append(f"cannot read search index: {error}")
    finally:
        conn.close()

    passed = [f"search index has {sum(counts.values()):,} rows ("
              + ", ".join(f"{kind} {counts.get(kind, 0):,}" for kind in KINDS)
              + f"; regions: {', '.join(regions or [])}); no leftover duplicates or excluded place names"]
    if LOCAL_REGION in (regions or []):
        passed.append("search samples found with correct municipality, single-row river, "
                      "address-style and hiragana queries")
    return _report(problems, passed)


def _check_local_samples(conn) -> list:
    # Common names occur all over Japan, so samples are looked up inside LOCAL_BOUNDS.
    west, south, east, north = LOCAL_BOUNDS
    inside = " AND lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?"
    box = (west, east, south, north)
    problems = []
    name, expected = SEARCH_MUNICIPALITY
    got = {m for (m,) in conn.execute(
        "SELECT municipality FROM search_items WHERE name = ? AND kind = 'place'" + inside, (name, *box))}
    if got != {expected}:
        problems.append(f"municipality of {name} is {got or 'empty'}, expected {expected}")

    for name, kind in SEARCH_SAMPLES:
        found = conn.execute("SELECT COUNT(*) FROM search_items WHERE name = ? AND kind = ?" + inside,
                             (name, kind, *box)).fetchone()[0]
        if not found:
            problems.append(f"{name} ({kind}) not in the search index within {LOCAL_BOUNDS}")

    name, region = SEARCH_UNTYPED_SHELTER
    found = conn.execute("SELECT COUNT(*) FROM search_items WHERE name = ? AND kind = 'mountain'"
                         " AND subkind = '避難小屋' AND region = ?", (name, region)).fetchone()[0]
    if not found:
        problems.append(f"{name} (amenity=shelter without shelter_type) not in the search index")

    name, min_km = SEARCH_SINGLE_RIVER
    lengths = [length for (length,) in conn.execute(
        "SELECT length_km FROM search_items WHERE name = ? AND kind = 'river'" + inside, (name, *box))]
    if len(lengths) != 1 or (lengths[0] or 0.0) < min_km:
        problems.append(f"{name} has {len(lengths)} row(s) ({lengths[:5]} km); expected one row "
                        f">= {min_km:.0f} km")

    query, name, municipality = SEARCH_ADDRESS_QUERY
    got = conn.execute(
        "SELECT COUNT(*) FROM search_items WHERE kind = 'place' AND name = ? AND municipality = ?"
        " AND search_key LIKE ?", (name, municipality, "%" + search_key(query) + "%")).fetchone()[0]
    if not got:
        problems.append(f"query {query!r} does not find {name} in {municipality}")

    query, expected = SEARCH_HIRAGANA
    hits = {row[0] for row in conn.execute(
        "SELECT DISTINCT name FROM search_items WHERE search_key LIKE ?", (query + "%",))}
    if expected not in hits:
        problems.append(f"hiragana query {query!r} does not find {expected}")
    return problems


# ---------------------------------------------------------------- tiles

def _label_tile_coverage(path: str, name: str, chain: list) -> tuple:
    """(tiles crossed by the line, of those with a z14-visible anchor, with any anchor)."""
    tiles = sorted({tile_xy(x, y, TILE_MAXZOOM) for x, y in chain})[:SAMPLE_TILE_LIMIT]
    with_line = with_z14 = with_any = 0
    for x, y in tiles:
        mine = [f for f in decode_tile(path, TILE_MAXZOOM, x, y)
                if f["properties"].get("名前") == name]
        if not any(f["geometry"]["type"] in ("LineString", "MultiLineString") for f in mine):
            continue
        with_line += 1
        points = [f for f in mine if f["geometry"]["type"] == "Point"]
        if points:
            with_any += 1
        if any(f["properties"]["優先度"] < FINE_LABEL_PRIORITY_OFFSET for f in points):
            with_z14 += 1
    return with_line, with_z14, with_any


def check_tiles(path: str, sample_lines: dict, sample_peak: Optional[tuple]) -> bool:
    """Re-open the tileset: label anchor coverage along sample lines, and a sample
    peak present both at z14 and at the zoom it should first appear at.

    `sample_lines` maps a name to (length_km, line); `sample_peak` is (point, minimum
    zoom). Samples outside the processed regions are skipped.
    """
    problems = []
    passed = []
    for name in TILE_SAMPLE_LINES:
        if name not in sample_lines:
            print(f"skip: {name} not in the processed regions")
            continue
        length_km, line = sample_lines[name]
        with_line, with_z14, with_any = _label_tile_coverage(path, name, line)
        if with_line == 0:
            problems.append(f"{name} has no line in any z{TILE_MAXZOOM} tile")
            continue
        ratio_z14, ratio_any = with_z14 / with_line, with_any / with_line
        if ratio_any < LABEL_TILE_COVERAGE_MIN:
            problems.append(f"{name}: anchors in only {ratio_any:.0%} of its tiles "
                            f"(need {LABEL_TILE_COVERAGE_MIN:.0%}); labels vanish when zoomed in")
        if ratio_z14 < MEDIUM_LABEL_TILE_COVERAGE_MIN:
            problems.append(f"{name}: z14-visible anchors in only {ratio_z14:.0%} of its tiles (need "
                            f"{MEDIUM_LABEL_TILE_COVERAGE_MIN:.0%}); check the band split in labels.label_points")
        passed.append(f"{name} ({length_km:.0f} km) crosses {with_line} z{TILE_MAXZOOM} tiles; "
                      f"anchors visible at z14 in {ratio_z14:.0%}, at z15+ in {ratio_any:.0%}")

    if sample_peak is None:
        print(f"skip: {TILE_SAMPLE_MOUNTAIN} not in the processed regions")
    else:
        (lon, lat), minzoom = sample_peak
        for zoom in (TILE_MAXZOOM, minzoom):
            x, y = tile_xy(lon, lat, zoom)
            names = {feature["properties"].get("名前") for feature in decode_tile(path, zoom, x, y)}
            if TILE_SAMPLE_MOUNTAIN not in names:
                problems.append(f"{TILE_SAMPLE_MOUNTAIN} missing from tile {zoom}/{x}/{y}")
            passed.append(f"{TILE_SAMPLE_MOUNTAIN} in tile {zoom}/{x}/{y}")
    return _report(problems, passed)

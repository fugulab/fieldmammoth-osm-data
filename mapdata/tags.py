"""Which OSM features are used, and how their tags are interpreted.

Values that end up in the output (layer names aside) are Japanese, because the
app displays them as-is: e.g. road grades 普通車 / 作業道 / 徒歩 and peak kinds
山頂 / 峠 / 鞍部.
"""

import re
from typing import Optional

# ---------------------------------------------------------------- tiles

# waterway values drawn as rivers. drain and ditch are left out: they are almost
# always irrigation channels and rarely carry a name. The value goes into the
# tiles untranslated: `river` does not mean "main stem" (wide tributaries are
# rivers, headwaters of a main stem are streams), and a Japanese label would
# suggest a distinction the data does not make.
RIVER_TYPES = {"river", "stream", "canal"}

# Roads: every named track is kept. Other highway types are dominated by urban
# streets, so they are kept only when the name marks them as a forest road.
ROAD_TYPES_ALL_NAMED = {"track"}
ROAD_TYPES_BY_NAME = {"unclassified", "service", "road", "path"}
ROAD_NAME_HINTS = ("林道", "林班", "作業道", "森林基幹道")

# Peaks. Volcanoes are treated as ordinary peaks: on this map they are mountain names.
PEAK_TYPES = {"peak", "volcano"}

# surface values that count as paved.
PAVED_SURFACES = {"paved", "asphalt", "concrete", "concrete:plates", "paving_stones"}

# Private-use characters, and everything beyond the BMP except the ideographic planes 2 and 3.
UNWANTED_NAME_CHARACTERS = re.compile("[\ue000-\uf8ff\U00010000-\U0001ffff\U00040000-\U0010ffff]")

# Plausible elevation range for Japan. Values outside it are tagging errors.
ELEVATION_RANGE_M = (-500.0, 4000.0)


def classify(props: dict) -> str:
    """Tile layer for a feature: "rivers", "roads", "bridges", "mountains", or "" to skip."""
    name = props.get("name") or ""

    # Bridges first. A bridge is usually its own way carrying the bridge's name;
    # treated as a road it would mix with the road's name.
    bridge_name = props.get("bridge:name") or ""
    if bridge_name.endswith("橋"):
        return "bridges"
    if name.endswith("橋") and (props.get("bridge") or props.get("man_made") == "bridge"):
        return "bridges"

    if not name:
        return ""

    if props.get("waterway") in RIVER_TYPES:
        return "rivers"

    highway = props.get("highway")
    if highway in ROAD_TYPES_ALL_NAMED:
        return "roads"
    if highway in ROAD_TYPES_BY_NAME and any(hint in name for hint in ROAD_NAME_HINTS):
        return "roads"

    # Peaks last: mountain_pass is sometimes tagged on the road itself, and checking
    # it first would turn a whole forest road into a pass.
    if props.get("mountain_pass") == "yes" or props.get("natural") in PEAK_TYPES | {"saddle"}:
        return "mountains"
    return ""


def road_grade(props: dict) -> str:
    """Three-level road grade used for line width.

    OSM in Japan rarely has width, tracktype or surface on tracks, but always has
    the highway type, so that is the base, refined by tracktype and surface:
      普通車 (passable by car): public road types, tracktype=grade1, or paved
      作業道 (forestry track):  the default for highway=track
      徒歩 (foot only):         highway=path, or tracktype=grade4/grade5
    """
    highway = props.get("highway")
    tracktype = props.get("tracktype") or ""
    is_paved = (props.get("surface") or "") in PAVED_SURFACES
    if highway == "path" or tracktype in ("grade4", "grade5"):
        return "徒歩"
    if highway in ("unclassified", "service", "road") or tracktype == "grade1" or is_paved:
        return "普通車"
    return "作業道"


def feature_name(props: dict, kind: str = "") -> str:
    """The name to display, without characters that do not belong in one.

    Emoji and flags occasionally slip into names, and private-use characters have
    no standard glyph. Beyond the Basic Multilingual Plane only planes 2 and 3 are
    kept: they hold the rarer kanji, which do occur in place names (𠮷, 𣇃).
    """
    if kind == "bridges":
        name = props.get("bridge:name") or props.get("name") or ""
    else:
        name = props.get("name") or ""
    return UNWANTED_NAME_CHARACTERS.sub("", name)


def parse_elevation(raw: Optional[str]) -> Optional[float]:
    """Parse an `ele` tag into meters, or None.

    Real values include "310m", "~550", "2766;2763.4" and occasionally a name.
    The first of multiple values is used; anything unparsable or implausible is dropped.
    """
    if raw is None:
        return None
    text = raw.split(";")[0].strip()
    if text.endswith("m"):
        text = text[:-1].strip()
    text = text.lstrip("~約")
    try:
        value = float(text)
    except ValueError:
        return None
    low, high = ELEVATION_RANGE_M
    return value if low <= value <= high else None


def mountain_type(props: dict) -> str:
    """山頂 (summit), 峠 (pass) or 鞍部 (saddle).

    When a node is tagged both as a pass and a saddle, 峠 wins: "a road crosses
    here" is more useful on a map than the landform.
    """
    if props.get("mountain_pass") == "yes":
        return "峠"
    if props.get("natural") == "saddle":
        return "鞍部"
    return "山頂"


# ---------------------------------------------------------------- search-only features

# place values that become place entries in the search index.
PLACE_TYPES = {"city", "town", "village", "suburb", "hamlet", "isolated_dwelling",
               "locality", "quarter", "neighbourhood"}
# Block numbers rather than place names: names ending in 丁目, and "<digits>条"
# (Sapporo-style grid blocks such as 北5条西). Only Arabic digits are matched so that
# real place names written with kanji numerals (三条市, 五条) survive.
PLACE_EXCLUDED_NAME = re.compile(r"丁目$|[0-9０-９]+条")
# Point names that are not places: bare trail stations ("六合目") without a mountain
# name, unassigned reclaimed land (所属未定地), railway signal stations, and
# provisional station names.
NOT_PLACE_NAME = re.compile(
    r"^(本|新|元祖)?[〇○一二三四五六七八九十0-9０-９.．]+合目$|所属未定|信号場$|[（(]仮称[）)]")

# admin_level values used for Japan: prefecture, municipality (including Tokyo's
# special wards), and wards of designated cities.
ADMIN_LEVEL_PREFECTURE = "4"
ADMIN_LEVEL_MUNICIPALITY = "7"
ADMIN_LEVEL_WARD = "8"

# natural=water values treated as named water bodies. None covers water areas
# without a `water` tag. Rivers, canals, moats and harbors are excluded.
WATER_BODY_TYPES = {None, "lake", "pond", "reservoir", "lagoon", "oxbow"}

# Mountain facilities and the Japanese subkind shown in the app.
MOUNTAIN_FACILITIES = {
    ("tourism", "alpine_hut"): "山小屋",
    ("tourism", "wilderness_hut"): "避難小屋",
    ("tourism", "viewpoint"): "展望台",
    ("highway", "trailhead"): "登山口",
}
# Huts and trailheads that are tagged differently but are common in Japan.
# amenity=shelter counts as a wilderness hut when shelter_type=basic_hut; when it is
# a weather_shelter whose name says hut (小屋, 石室, ...); or when shelter_type is
# missing and the name contains 避難小屋. Widening the last rule to 小屋 would pull
# in staffed huts.
SHELTER_HUT_TYPES = {"basic_hut"}
SHELTER_NAMED_HUT_TYPES = {"weather_shelter"}
SHELTER_HUT_NAME = re.compile(r"避難小屋|石室|小屋|ヒュッテ")
SHELTER_UNTYPED_HUT_NAME = re.compile(r"避難小屋")
# Shelters that are clearly not huts: ruins (…跡), wildlife hides (観察小屋), and
# urban buildings that carry basic_hut (管理棟, 倉庫, 休憩スペース).
SHELTER_HUT_NAME_EXCLUDED = re.compile(r"跡$|観察|管理棟|倉庫|休憩スペース")
# Points whose name ends in 登山口 ("trailhead") are trailheads unless they are
# tagged as something else that is merely named after one: bus stops, stations,
# parking lots, junctions, places, shops, lodging. key -> excluded values (None = any).
TRAILHEAD_NAME = re.compile(r"登山口$")
TRAILHEAD_NAME_EXCLUDED = {
    "public_transport": None, "railway": None, "amenity": None, "place": None, "shop": None,
    "highway": None,               # highway=trailhead is already matched above
    "tourism": {"hotel", "hostel", "guest_house", "motel", "camp_site", "caravan_site"},
}


def is_excluded_place_name(name: str) -> bool:
    return bool(PLACE_EXCLUDED_NAME.search(name) or NOT_PLACE_NAME.search(name))


def mountain_facility(props: dict, geometry_type: str) -> Optional[str]:
    """Subkind for huts and trailheads not tagged with MOUNTAIN_FACILITIES, or None."""
    name = props.get("name") or ""
    if props.get("amenity") == "shelter":
        shelter_type = props.get("shelter_type")
        if SHELTER_HUT_NAME_EXCLUDED.search(name):
            return None
        if shelter_type in SHELTER_HUT_TYPES:
            return "避難小屋"
        if shelter_type in SHELTER_NAMED_HUT_TYPES and SHELTER_HUT_NAME.search(name):
            return "避難小屋"
        if shelter_type is None and SHELTER_UNTYPED_HUT_NAME.search(name):
            return "避難小屋"
        return None
    if geometry_type == "Point" and TRAILHEAD_NAME.search(name):
        for key, values in TRAILHEAD_NAME_EXCLUDED.items():
            if key in props and (values is None or props[key] in values):
                return None
        return "登山口"
    return None


def search_extra_kind(props: dict, geometry_type: str) -> Optional[tuple]:
    """(kind, subkind) for a search-only feature, or None.

    Order matters: mountain facility, then coast, then water, then place, so the
    more specific kind wins (a cape also tagged place=locality is a coast entry; a
    viewpoint on an island is a viewpoint).
    """
    for (key, value), subkind in MOUNTAIN_FACILITIES.items():
        if props.get(key) == value:
            return "mountain", subkind
    facility = mountain_facility(props, geometry_type)
    if facility:
        return "mountain", facility
    natural = props.get("natural")
    place = props.get("place")
    if natural in ("cape", "bay", "beach") or place in ("island", "islet"):
        return "coast", None
    if props.get("waterway") in ("waterfall", "dam") or natural in ("spring", "valley"):
        return "water", None
    if natural == "water" and props.get("water") in WATER_BODY_TYPES:
        return "water", None
    # Places come from nodes only; place tags on areas duplicate administrative
    # boundaries, which are handled separately.
    if place in PLACE_TYPES and geometry_type == "Point":
        return "place", place
    return None

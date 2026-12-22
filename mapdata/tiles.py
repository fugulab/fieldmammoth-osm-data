"""Writing the intermediate GeoJSON, running tippecanoe, and reading tiles back."""

import contextlib
import json
import math
import os
import shutil
import sqlite3
import subprocess

from . import ATTRIBUTION, LICENSE
from .labels import TILE_MAXZOOM, TILE_MINZOOM

LAYERS = ("rivers", "roads", "bridges", "mountains")
TILESET_NAME = "FieldMammoth 地図データ（OpenStreetMap）"


def layer_path(work_dir: str, layer: str) -> str:
    return os.path.join(work_dir, f"osm-{layer}.geojsonl")


def write_feature(out, geometry: dict, props: dict, minzoom: int) -> None:
    """Write one line of newline-delimited GeoJSON for tippecanoe.

    The minimum zoom must be given in the feature-level "tippecanoe" object.
    Written as a property ("tippecanoe:minzoom"), it is silently passed through
    as an ordinary attribute.
    """
    out.write(json.dumps({
        "type": "Feature",
        "tippecanoe": {"minzoom": minzoom},
        "properties": props,
        "geometry": geometry,
    }, ensure_ascii=False, separators=(",", ":")) + "\n")


def build_mbtiles(work_dir: str, output_path: str) -> None:
    """Build the four-layer tileset from the intermediate files.

    tippecanoe records its command line in the `generator_options` metadata. It
    runs inside the work directory with bare file names so that no local paths
    end up in a file that is shipped to every user.
    """
    name = os.path.basename(output_path)
    command = [
        "tippecanoe",
        "-o", name,
        "--force",
        "-n", TILESET_NAME,
        "-A", ATTRIBUTION,
        f"-z{TILE_MAXZOOM}",
        f"-Z{TILE_MINZOOM}",
        # Minimum zooms are assigned per feature, so automatic dropping should stay
        # minimal; it is still needed where a single tile would exceed the size limit.
        "--drop-densest-as-needed",
        "--extend-zooms-if-still-dropping",
        "--no-tile-compression",   # the app serves tiles as stored
    ]
    for layer in LAYERS:
        command += ["-L", f"{layer}:{os.path.basename(layer_path(work_dir, layer))}"]
    print("tippecanoe:", " ".join(command), flush=True)
    subprocess.run(command, check=True, cwd=work_dir)
    shutil.move(os.path.join(work_dir, name), output_path)


def finalize_metadata(path: str) -> bool:
    """Add the `license` entry and make sure no local path is left in the file.

    tippecanoe writes `attribution` (-A) but has no option for the license.
    VACUUM rewrites the database so that no stale text survives in free pages, and
    the check reads the raw bytes for the same reason. Returns False on failure.
    """
    home = os.path.expanduser("~")
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO metadata (name, value) VALUES ('license', ?) "
            "ON CONFLICT(name) DO UPDATE SET value = excluded.value", (LICENSE,))
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("VACUUM")
    leaked = 0
    if len(home) > 1:          # HOME=/ (some containers) would match everything
        with open(path, "rb") as f:
            leaked = f.read().count(home.encode("utf-8"))
    if leaked:
        print(f"FAIL: {leaked} occurrence(s) of the home directory path in {path}")
        return False
    print("OK: tileset metadata has attribution and license, and no local paths")
    return True


def tile_xy(lon: float, lat: float, zoom: int) -> tuple:
    """Web Mercator tile column and row containing the point."""
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def decode_tile(path: str, zoom: int, x: int, y: int) -> list:
    """Features of one tile, decoded with tippecanoe-decode. Empty if there is no such tile.

    Reading the finished tiles (rather than the intermediate files) also catches
    features that tippecanoe dropped.
    """
    result = subprocess.run(["tippecanoe-decode", path, str(zoom), str(x), str(y)],
                            check=True, stdout=subprocess.PIPE, encoding="utf-8")
    if not result.stdout:
        return []
    tile = json.loads(result.stdout)
    # tippecanoe-decode answers with a tile from a lower zoom when it finds one.
    if tile["properties"]["zoom"] != zoom:
        return []
    return [feature for layer in tile["features"] for feature in layer["features"]]

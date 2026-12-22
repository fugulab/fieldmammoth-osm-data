"""Thin wrappers around the osmium command-line tool.

Each regional .osm.pbf is first reduced to the handful of tags we care about
(`osmium tags-filter`, which cuts the input to well under a third), then
exported as GeoJSON Text Sequences (`osmium export -f geojsonseq`) that are
streamed one feature at a time.
"""

import json
import os
import re
import subprocess
from typing import Iterator

from .tags import ADMIN_LEVEL_MUNICIPALITY, ADMIN_LEVEL_PREFECTURE, ADMIN_LEVEL_WARD


def run(command: list) -> None:
    subprocess.run(command, check=True)


def region_of(pbf_path: str) -> str:
    """Region name from a Geofabrik file name ("hokkaido-latest.osm.pbf" -> "hokkaido")."""
    return os.path.basename(pbf_path).replace("-latest.osm.pbf", "")


def _filter_and_export(pbf_path: str, work_dir: str, suffix: str, filters: list) -> str:
    base = region_of(pbf_path)
    filtered = os.path.join(work_dir, f"{base}{suffix}-filtered.osm.pbf")
    exported = os.path.join(work_dir, f"{base}{suffix}.geojsonl")
    run(["osmium", "tags-filter", pbf_path, *filters, "-o", filtered, "--overwrite"])
    run(["osmium", "export", filtered, "-f", "geojsonseq",
         "--add-unique-id=type_id", "-o", exported, "--overwrite"])
    os.remove(filtered)
    return exported


def extract_map_features(pbf_path: str, work_dir: str) -> str:
    """Export everything that may become a river, track, bridge or peak label.

    `n/` and `w/` restrict a filter to nodes or ways. Peaks are nearly always
    nodes, but a few are mapped as ways, so both are kept.
    """
    return _filter_and_export(pbf_path, work_dir, "", [
        "w/waterway",
        "w/highway=track,unclassified,service,road,path",
        "w/man_made=bridge",
        "w/bridge",
        "n/natural=peak,volcano,saddle",
        "n/mountain_pass",
        "w/natural=peak,volcano,saddle",
        "w/mountain_pass",
    ])


def extract_search_features(pbf_path: str, work_dir: str) -> str:
    """Export the features that only go into the search index (places, water bodies,
    coastal features, mountain huts and the like).

    Kept separate from extract_map_features so that large areas such as lakes and
    administrative boundaries never reach the tile pipeline.

    Administrative boundaries are relations (`r/`), which osmium assembles into areas.
    """
    return _filter_and_export(pbf_path, work_dir, "-search", [
        "n/place", "w/place", "r/place",
        # Prefectures, municipalities and city wards only; finer levels are numerous and slow.
        f"r/admin_level={ADMIN_LEVEL_PREFECTURE},{ADMIN_LEVEL_MUNICIPALITY},{ADMIN_LEVEL_WARD}",
        "nw/natural=water,spring,valley,cape,bay,beach", "r/natural=water,bay,beach",
        "nw/waterway=waterfall,dam",
        "nw/tourism=alpine_hut,wilderness_hut,viewpoint",
        "n/highway=trailhead",
        # Huts and trailheads tagged in other ways; narrowed down by tags.mountain_facility.
        "nw/amenity=shelter",
        "n/name=*登山口",
        # Golf courses, used to drop lightning shelters that are tagged like mountain huts.
        "wr/leisure=golf_course",
    ])


def read_features(path: str) -> Iterator[dict]:
    """Yield features from a GeoJSON Text Sequence file.

    Every record starts with an ASCII record separator (0x1E, RFC 8142).
    """
    with open(path, encoding="utf-8") as f:
        for line in f:
            yield json.loads(line.lstrip("\x1e"))


def source_id(feature: dict) -> str:
    """Id of the OSM object a feature was made from ("n1", "w1" or "r1").

    osmium numbers areas on their own: "a<2n>" comes from the closed way n and
    "a<2n+1>" from the relation n. Unless its tags settle the matter, a closed way
    is exported twice, first as a line and then as an area.
    """
    osm_id = feature["id"]
    if not osm_id.startswith("a"):
        return osm_id
    number, is_relation = divmod(int(osm_id[1:]), 2)
    return f"{'r' if is_relation else 'w'}{number}"


def _opl_unescape(text: str) -> str:
    """Undo OPL's %hex% escaping."""
    return re.sub(r"%([0-9a-fA-F]+)%", lambda m: chr(int(m.group(1), 16)), text)


def _opl_fields(line: str) -> dict:
    return {token[0]: token[1:] for token in line.split() if token}


def prefecture_label_points(pbf_path: str, work_dir: str) -> list:
    """[(name, (lon, lat)), ...] for every prefecture relation that has a `label`
    member node (or, failing that, an `admin_centre`).

    Some prefecture boundaries cannot be assembled into areas (a gap anywhere in
    the outline makes osmium skip them silently), but the prefecture still needs a
    search entry. GeoJSON export does not expose relation members, so the relations
    are read as OPL and the member nodes looked up with `osmium getid`.
    """
    base = region_of(pbf_path)
    relations_path = os.path.join(work_dir, f"{base}-prefectures.opl")
    nodes_path = os.path.join(work_dir, f"{base}-prefecture-nodes.opl")
    run(["osmium", "tags-filter", pbf_path, f"r/admin_level={ADMIN_LEVEL_PREFECTURE}",
         "--omit-referenced", "-f", "opl", "-o", relations_path, "--overwrite"])
    wanted = {}                    # node id -> prefecture name (label wins over admin_centre)
    with open(relations_path, encoding="utf-8") as f:
        for line in f:
            fields = _opl_fields(line)
            tags = dict(item.split("=", 1) for item in fields.get("T", "").split(",") if "=" in item)
            tags = {_opl_unescape(k): _opl_unescape(v) for k, v in tags.items()}
            if tags.get("boundary") != "administrative" or not tags.get("name"):
                continue
            roles = {}
            for member in fields.get("M", "").split(","):
                ref, _, role = member.partition("@")
                if ref.startswith("n"):
                    roles.setdefault(_opl_unescape(role), ref[1:])
            node = roles.get("label") or roles.get("admin_centre")
            if node:
                wanted[node] = tags["name"]
    os.remove(relations_path)
    if not wanted:
        return []
    # getid exits with 1 when some requested nodes are not in this regional extract
    # (an admin_centre outside the region). Using the nodes that were found is fine.
    result = subprocess.run(["osmium", "getid", pbf_path, *[f"n{n}" for n in wanted],
                             "-f", "opl", "-o", nodes_path, "--overwrite"])
    if result.returncode not in (0, 1) or not os.path.exists(nodes_path):
        raise subprocess.CalledProcessError(result.returncode, result.args)
    points = []
    with open(nodes_path, encoding="utf-8") as f:
        for line in f:
            fields = _opl_fields(line)
            node = fields.get("n")
            if node in wanted and fields.get("x") and fields.get("y"):
                points.append((wanted[node], (float(fields["x"]), float(fields["y"]))))
    os.remove(nodes_path)
    return points

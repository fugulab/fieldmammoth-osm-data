import json
import os
import tempfile
import unittest

from mapdata.build import _read_region

RING = [[138.0, 35.0], [138.1, 35.0], [138.1, 35.1], [138.0, 35.0]]


class ReadRegionTest(unittest.TestCase):
    def read(self, *features):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "region.geojsonl")
            with open(path, "w", encoding="utf-8") as f:
                for osm_id, geometry_type, coordinates, props in features:
                    f.write("\x1e" + json.dumps({
                        "type": "Feature", "id": osm_id, "properties": props,
                        "geometry": {"type": geometry_type, "coordinates": coordinates}}) + "\n")
            return _read_region(path, set())

    def test_a_closed_way_exported_as_line_and_area_counts_once(self):
        road = {"highway": "track", "name": "大沢林道"}
        bridge = {"man_made": "bridge", "name": "大橋"}
        features = self.read(("w1", "LineString", RING, road), ("w2", "LineString", RING, bridge),
                             ("a2", "Polygon", [RING], road), ("a4", "Polygon", [RING], bridge))
        self.assertEqual([len(lines) for lines in features.roads.values()], [1])
        self.assertEqual(len(features.bridges), 1)

    def test_a_bridge_exported_only_as_an_area_is_kept(self):
        features = self.read(("a4", "Polygon", [RING], {"man_made": "bridge", "name": "大橋"}))
        self.assertEqual(features.bridges, [("大橋", [tuple(point) for point in RING])])

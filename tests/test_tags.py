import unittest

from mapdata.tags import feature_name, parse_elevation


class ParseElevationTest(unittest.TestCase):
    def test_values_found_in_the_data(self):
        for raw, expected in {"310": 310.0, "310m": 310.0, "310 m": 310.0, "~550": 550.0, "約550m": 550.0,
                              "2766;2763.4": 2766.0, "-3.5": -3.5}.items():
            with self.subTest(raw):
                self.assertEqual(parse_elevation(raw), expected)

    def test_rejects_what_is_not_an_elevation_in_japan(self):
        for raw in (None, "", "駒ヶ岳", "9999", "nan"):
            with self.subTest(raw):
                self.assertIsNone(parse_elevation(raw))


class FeatureNameTest(unittest.TestCase):
    def test_bridge_name_wins_for_bridges_only(self):
        props = {"name": "国道1号", "bridge:name": "大橋"}
        self.assertEqual(feature_name(props, "bridges"), "大橋")
        self.assertEqual(feature_name(props, "roads"), "国道1号")

    def test_drops_emoji_and_private_use_characters(self):
        self.assertEqual(feature_name({"name": "桜\U0001F338橋\ue000"}), "桜橋")

    def test_keeps_kanji_beyond_the_basic_multilingual_plane(self):
        self.assertEqual(feature_name({"name": "住𠮷橋"}, "bridges"), "住𠮷橋")

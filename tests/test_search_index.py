import unittest

from mapdata.search_index import RiverEndsOnWater, RiverPiece, river_search_rows, search_key


class SearchKeyTest(unittest.TestCase):
    def test_spellings_of_the_same_name_share_a_key(self):
        for name in ("ウソッコ沢", "うそっこ沢", "ｳｿｯｺ沢"):
            with self.subTest(name):
                self.assertEqual(search_key(name), "うそっこ沢")
        self.assertEqual(search_key("Ｒ１号ヴ"), "r1号ゔ")


class RiverRowsTest(unittest.TestCase):
    # Two pieces of about 11 km with a gap of about 1 km.
    UPSTREAM = [(138.0, 35.21), (138.0, 35.11)]
    DOWNSTREAM = [(138.0, 35.10), (138.0, 35.00)]

    def rows(self, lake):
        pieces = [RiverPiece("大川", chain, 11.1, "chubu") for chain in (self.UPSTREAM, self.DOWNSTREAM)]
        water = RiverEndsOnWater(pieces)
        water.begin_region()
        water.add_water("a1", [[lake]])
        return river_search_rows(pieces, water)

    def test_joins_a_river_across_its_reservoir(self):
        lake = [(137.99, 35.095), (138.01, 35.095), (138.01, 35.115), (137.99, 35.115), (137.99, 35.095)]
        rows = self.rows(lake)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].length_km, 0.21 * 111, places=1)

    def test_keeps_rivers_apart_that_do_not_meet_the_same_water(self):
        lake = [(137.99, 35.105), (138.01, 35.105), (138.01, 35.115), (137.99, 35.115), (137.99, 35.105)]
        self.assertEqual(len(self.rows(lake)), 2)

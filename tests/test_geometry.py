import unittest

from mapdata.geometry import interior_point, merge_segments, point_in_rings


class MergeSegmentsTest(unittest.TestCase):
    def test_joins_shared_end_points_regardless_of_direction(self):
        segments = [[(1, 0), (2, 0)], [(1, 0), (0, 0)], [(3, 0), (2, 0)]]
        self.assertEqual(merge_segments(segments), [[(0, 0), (1, 0), (2, 0), (3, 0)]])

    def test_does_not_join_lines_that_are_only_close(self):
        segments = [[(0, 0), (1, 0)], [(1.000001, 0), (2, 0)]]
        self.assertEqual(merge_segments(segments), segments)

    def test_uses_every_segment_once_at_a_confluence(self):
        segments = [[(0, 0), (1, 0)], [(1, 0), (2, 0)], [(1, 0), (1, 1)]]
        self.assertEqual(merge_segments(segments), [[(0, 0), (1, 0), (2, 0)], [(1, 0), (1, 1)]])


class InteriorPointTest(unittest.TestCase):
    def test_centroid_of_a_pond_a_few_meters_across(self):
        x, y, size = 138.2, 35.3, 0.00002
        pond = [(x, y), (x + size, y), (x + size, y + size), (x, y + size), (x, y)]
        cx, cy = interior_point([[pond]])
        self.assertAlmostEqual(cx, x + size / 2, places=9)
        self.assertAlmostEqual(cy, y + size / 2, places=9)

    def test_stays_inside_when_the_centroid_is_outside(self):
        horseshoe = [(0, 0), (3, 0), (3, 3), (2, 3), (2, 1), (1, 1), (1, 3), (0, 3), (0, 0)]
        self.assertTrue(point_in_rings(*interior_point([[horseshoe]]), [horseshoe]))

    def test_avoids_holes(self):
        outer = [(0, 0), (4, 0), (4, 4), (0, 4), (0, 0)]
        island = [(1, 1), (3, 1), (3, 3), (1, 3), (1, 1)]
        self.assertTrue(point_in_rings(*interior_point([[outer, island]]), [outer, island]))

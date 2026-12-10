import unittest
from pathlib import Path
from nve_routing import directed_network, read_rivers, select_network, TerrainSurface


def reach(oid, a, b, lake=None):
    return dict(objectId=oid, points=[a, b], lakeId=lake)


class HeightSurface:
    def __init__(self, overrides=None):
        self.overrides = overrides or {}

    def height(self, point):
        return self.overrides[point] if point in self.overrides else point[1] * 2


class NveRoutingTests(unittest.TestCase):
    def setUp(self):
        self.reaches = [
            reach(1, (0, 30), (0, 20)),
            reach(2, (10, 30), (0, 20)),
            reach(3, (0, 20), (0, 10), 1885),
            reach(4, (0, 10), (0, 0)),
            reach(5, (100, 30), (100, 20)),
        ]

    def test_only_connected_source_directions_are_selected(self):
        selected, outlet, receivers, order, _, _ = select_network(self.reaches, HeightSurface())
        self.assertEqual(selected, {0, 1, 2})
        self.assertEqual(outlet, 2)
        self.assertEqual(receivers[:4], [2, 2, 3, -1])
        self.assertLess(order.index(0), order.index(2))
        self.assertLess(order.index(1), order.index(2))

    def test_cycles_and_ambiguous_or_reversed_directions_fail(self):
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            directed_network([reach(1, (0, 0), (1, 0)), reach(2, (1, 0), (0, 0))])
        reversed_reaches = [*self.reaches]
        reversed_reaches[0] = reach(1, (0, 20), (0, 30))
        with self.assertRaisesRegex(ValueError, "Ambiguous downstream"):
            directed_network(reversed_reaches)

    def test_missing_terrain_or_uphill_reach_never_gets_a_synthetic_bridge(self):
        for height, reason in [(None, "outsideTerrain"), (0, "uphillOver10m")]:
            with self.subTest(reason=reason):
                selected, _, _, _, rejected, _ = select_network(self.reaches, HeightSurface({(0, 30): height}))
                self.assertEqual(selected, {1, 2})
                self.assertEqual(rejected[reason], 1)

    def test_lake_exit_requires_downstream_direction_evidence(self):
        with self.assertRaisesRegex(ValueError, "corroborate lake exit direction"):
            select_network(self.reaches, HeightSurface({(0, 0): 20}))
        with self.assertRaisesRegex(ValueError, "one unambiguous"):
            select_network([*self.reaches, reach(6, (200, 30), (200, 20), 1885)], HeightSurface())

    def test_drape_uses_triangles_and_refuses_outside_mesh(self):
        surface = TerrainSurface([(0, 0, 10), (10, 0, 20), (0, 10, 30)], [(0, 1, 2)])
        self.assertAlmostEqual(surface.height((2, 3)), 18)
        self.assertIsNone(surface.height((9, 9)))
        self.assertAlmostEqual(sum(surface.areas), 50)

    def test_preserved_source_is_singlepart_and_has_a_directed_lake_network(self):
        source = Path(__file__).parent / "data/lauvastolvatnet-nve-rivers.gpkg"
        reaches = read_rivers(source)
        receivers, _ = directed_network(reaches)
        lake = {index for index, value in enumerate(reaches) if value["lakeId"] == 1885}
        exits = [index for index in lake if receivers[index] not in lake]
        self.assertEqual(len(exits), 1)
        self.assertEqual(reaches[exits[0]]["reachId"], "036020024")
        for index in lake:
            while index in lake:
                following = receivers[index]
                if following in lake:
                    self.assertEqual(reaches[index]["points"][-1], reaches[following]["points"][0])
                index = following


if __name__ == "__main__":
    unittest.main()

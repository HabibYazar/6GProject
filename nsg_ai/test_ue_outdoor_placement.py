"""UEs must start outdoors, or ns-3 aborts the run at t=0.

The engine walks UEs with RandomWalk2dOutdoorMobilityModel, which asserts
`!inside` for every node at start (random-walk-2d-outdoor-mobility-model.cc:305).
Seen on the lab machine with 6 cells / 150 UEs and a building layout.
"""
import math
import unittest

import main
from schema import NSGSimulationConfig


def _parse_rects(s):
    out = []
    for rec in (s or "").split(";"):
        if rec:
            f = [float(v) for v in rec.split(",")[:4]]
            out.append(tuple(f))
    return out


def _parse_pts(s):
    return [tuple(float(v) for v in rec.split(",")[:2]) for rec in s.split(";") if rec]


def _inside(p, rects):
    return any(r[0] <= p[0] <= r[1] and r[2] <= p[1] <= r[3] for r in rects)


class EnsureOutdoorUnitTests(unittest.TestCase):

    def test_gap_between_close_buildings_no_longer_traps_ue(self):
        # Two boxes 0.5 m apart, the minimum deoverlap_buildings keeps. A UE in
        # the left box, nearest its gap-side wall, used to be pushed into the
        # right box and back until the retries ran out.
        rects = [(1000.0, 1100.0, 1000.0, 1300.0, 0, 20, 2, 1, 1, 1, 1),
                 (1100.5, 1200.5, 1000.0, 1300.0, 0, 20, 2, 1, 1, 1, 1)]
        ue = [(1099.0, 1150.0)]
        old = main._push_out_of_buildings(ue, rects)
        self.assertTrue(_inside(old[0], rects), "repro: old guard leaves it indoors")

        fixed = main._ensure_outdoor(old, rects, [])
        self.assertFalse(_inside(fixed[0], rects))
        self.assertTrue(main._placement_ok(*fixed[0], rects, []))

    def test_cell_push_cannot_move_ue_into_building(self):
        # Cell 2 m outside a wall, UE between them: the radial push off the cell
        # used to land 10 m away, inside the building.
        rects = [(1000.0, 1100.0, 1000.0, 1300.0, 0, 20, 2, 1, 1, 1, 1)]
        bs = [(1105.0, 1150.0)]
        pts = main._separate_ues(main._push_out_of_buildings([(1103.0, 1150.0)], rects), bs)
        self.assertTrue(_inside(pts[0], rects), "repro: old guard chain ends indoors")

        fixed = main._ensure_outdoor(pts, rects, bs)
        self.assertTrue(main._placement_ok(*fixed[0], rects, bs))

    def test_valid_positions_are_untouched(self):
        rects = [(1000.0, 1100.0, 1000.0, 1300.0, 0, 20, 2, 1, 1, 1, 1)]
        bs = [(2000.0, 2000.0)]
        pts = [(1200.0, 1200.0), (500.0, 700.0), (1050.0, 1400.0)]
        self.assertEqual(main._ensure_outdoor(pts, rects, bs), pts)

    def test_ue_inside_building_far_from_any_exit_candidate(self):
        # Boxed in on all sides by close neighbours: only the spiral search helps.
        rects = []
        for i in range(3):
            for j in range(3):
                x0, y0 = 1000.0 + i * 50.5, 1000.0 + j * 50.5
                rects.append((x0, x0 + 50.0, y0, y0 + 50.0, 0, 20, 2, 1, 1, 1, 1))
        fixed = main._ensure_outdoor([(1075.0, 1075.0)], rects, [])
        self.assertTrue(main._placement_ok(*fixed[0], rects, []))


def _dense_city_config(n_ue=150):
    buildings = []
    k = 0
    # A 6x6 block grid with 0.6 m alleys (kept by deoverlap), right where the
    # UEs spawn, so many UEs start inside and their exits hit neighbours.
    for i in range(6):
        for j in range(6):
            x0, y0 = -180 + i * 60.6, -180 + j * 60.6
            buildings.append({
                "id": f"b{k}",
                "bounds": {"x_min": x0, "x_max": x0 + 60, "y_min": y0,
                           "y_max": y0 + 60, "z_min": 0, "z_max": 25},
            })
            k += 1
    cells = []
    for c, (x, y) in enumerate([(-250, -250), (250, -250), (-250, 250),
                                (250, 250), (0, -260), (0, 260)]):
        cells.append({
            "id": f"gnb-{c}", "name": f"gNB {c}",
            "position": {"x": x, "y": y, "z": 30},
            "radio": {"band": {"label": "n77", "frequency_mhz": 3600,
                               "bandwidth_mhz": 50}},
        })
    return NSGSimulationConfig.model_validate({
        "name": "Dense city placement",
        "base_stations": cells,
        "ue_groups": [{
            "id": "crowd", "name": "Crowd", "count": n_ue,
            "spawn_position": {"x": 0, "y": 0},
            "mobility": {"pattern": "pedestrian", "speed_mps": 1.0},
            "services": [{"slice_type": "eMBB", "qos_id": 9}],
        }],
        "buildings": buildings,
        "settings": {"random_seed": 42},
    })


class NsoranParamsPlacementTests(unittest.TestCase):

    def test_every_engine_ue_starts_outdoors(self):
        params = main.nsoran_params(_dense_city_config())
        rects = _parse_rects(params["buildings"])
        ues = _parse_pts(params["ue_positions"])
        self.assertGreater(len(rects), 10, "the layout must actually reach the engine")
        self.assertEqual(len(ues), params["n_ue"])
        indoor = [p for p in ues if _inside(p, rects)]
        self.assertEqual(indoor, [], f"{len(indoor)} UE(s) would abort ns-3 at t=0")

    def test_no_ue_on_a_base_station(self):
        params = main.nsoran_params(_dense_city_config())
        bs = _parse_pts(params["gnb_positions"]) + [(main._SCEN_CENTER, main._SCEN_CENTER)]
        for p in _parse_pts(params["ue_positions"]):
            # 0.1 m slack for the engine file's rounding.
            self.assertGreaterEqual(min(math.hypot(p[0] - b[0], p[1] - b[1]) for b in bs),
                                    main._MIN_UE_BS_M - 0.1)


if __name__ == "__main__":
    unittest.main()

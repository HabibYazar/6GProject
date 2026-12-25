"""The coverage grid the station map draws: best-server cell and SINR per point.

The map colours each point by `cell` (best-server view) and `sinr` (quality
view), so both must be present, `cell` must be the cell with the strongest
RSRP there, and a point right in front of a cell must be served by it.
"""
from fastapi.testclient import TestClient

import ns3_bridge
from schema import NSGSimulationConfig


def _cell(i, x, y, az, typ="cosine"):
    return {
        "id": f"c{i}", "name": f"Cell {i}", "position": {"x": x, "y": y, "z": 25},
        "radio": {
            "band": {"label": "n78", "frequency_mhz": 3500, "bandwidth_mhz": 50, "numerology": 1},
            "tx_power_dbm": 43,
            "antenna": {"type": typ, "azimuth_deg": az, "tilt_deg": 6, "gain_dbi": 15,
                        "horizontal_beamwidth_deg": 65, "vertical_beamwidth_deg": 10},
        },
    }


def _cfg():
    return NSGSimulationConfig.model_validate({
        "name": "map",
        "base_stations": [_cell(1, -300, 0, 90), _cell(2, 300, 0, 270), _cell(3, 0, 400, 0, "isotropic")],
        "ue_groups": [{"id": "u1", "name": "g", "count": 5, "spawn_position": {"x": 0, "y": 0},
                       "mobility": {"pattern": "static", "speed_mps": 0},
                       "services": [{"slice_type": "eMBB", "qos_id": 9}]}],
        "buildings": [],
        "area": {"x_min": -600, "x_max": 600, "y_min": -500, "y_max": 600, "resolution_m": 50},
    })


def test_every_point_has_cell_and_sinr():
    cfg = _cfg()
    pts = ns3_bridge.rsrp_heatmap(cfg)
    ids = {b.id for b in cfg.base_stations}
    assert pts
    for p in pts:
        assert p["cell"] in ids
        assert isinstance(p["sinr"], float)
    # Several cells must actually win somewhere, or the best-server view is one colour.
    assert len({p["cell"] for p in pts}) == 3


def test_cell_is_the_strongest_and_owns_its_boresight():
    cfg = _cfg()
    pts = {(p["x"], p["y"]): p for p in ns3_bridge.rsrp_heatmap(cfg)}
    # 150 m in front of cell 1 (it faces East) is cell 1's; mirror for cell 2.
    near = lambda x, y: min(pts, key=lambda k: (k[0] - x) ** 2 + (k[1] - y) ** 2)
    assert pts[near(-150, 0)]["cell"] == "c1"
    assert pts[near(150, 0)]["cell"] == "c2"
    assert pts[near(0, 550)]["cell"] == "c3"
    # SINR falls off toward the c1/c2 border, where they interfere most.
    assert pts[near(-150, 0)]["sinr"] > pts[near(0, 0)]["sinr"]


def test_run_simulation_passes_the_fields_through(monkeypatch):
    # The response model is what drops unknown fields: make sure it keeps these.
    import main
    client = TestClient(main.app)
    r = client.post("/run-simulation", json=_cfg().model_dump(mode="json"))
    assert r.status_code == 200, r.text
    hm = r.json()["heatmap"]
    assert hm and {"x", "y", "rsrp", "cell", "sinr"} <= set(hm[0])

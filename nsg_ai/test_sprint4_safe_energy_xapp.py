"""Offline regression tests for the guarded energy-saving xApp."""
import unittest
from copy import deepcopy
from safe_energy_xapp import GuardedEnergyXApp


def report(tick, *, off=(), faulted=(), traffic=1.0, qos=99.0, busy=None, load=None):
    busy = busy or {}
    load = load or {}
    cells = []
    for cid in ("gnb-1", "gnb-2", "gnb-3"):
        cells.append({
            "id": cid,
            "active": cid not in off and cid not in faulted,
            "faulted": cid in faulted,
            "connected_ues": busy.get(cid, 2 if cid == "gnb-1" else 0),
            "prb_used_pct": load.get(cid, 30 if cid == "gnb-1" else 0),
        })
    return {
        "tick": tick, "cells": cells,
        "slices": [{"slice": "eMBB", "throughput_mbps": 10, "qos_score": qos}],
        "anomalies": {"demand_multiplier": traffic},
        "control_state": {"disabled_cells": list(off)},
    }


class GuardedEnergyXAppTests(unittest.TestCase):
    def setUp(self):
        self.policy = GuardedEnergyXApp()

    def _sleep(self):
        self.assertEqual(self.policy.decide(report(1)), [])
        commands = self.policy.decide(report(2))
        self.assertEqual(commands, [
            {"action": "cell_power", "cell": "gnb-3", "state": "off"}
        ])
        self.policy.observe_ack(commands[0], {"success": True})

    def test_idle_confirmation_before_sleep(self):
        self.assertEqual(self.policy.decide(report(1)), [])
        self.assertEqual(self.policy.decide(report(1)), [])
        self.assertEqual(self.policy.decide(report(2)), [
            {"action": "cell_power", "cell": "gnb-3", "state": "off"}
        ])

    def test_never_sleep_below_minimum_online_cells(self):
        self.policy = GuardedEnergyXApp(min_online_cells=3)
        self.assertEqual(self.policy.decide(report(1)), [])
        self.assertEqual(self.policy.decide(report(2)), [])

    def test_never_sleep_busy_or_overloaded_cells(self):
        self.assertEqual(self.policy.decide(report(1, busy={"gnb-2": 1, "gnb-3": 1})), [])
        self.assertEqual(self.policy.decide(report(2, busy={"gnb-2": 1, "gnb-3": 1})), [])
        self.assertEqual(self.policy.decide(report(3, load={"gnb-1": 95})), [])
        self.assertEqual(self.policy.decide(report(4, load={"gnb-1": 95})), [])

    def test_failed_ack_does_not_claim_cell(self):
        self.policy.decide(report(1))
        cmd = self.policy.decide(report(2))[0]
        self.policy.observe_ack(cmd, {"success": False})
        self.assertEqual(self.policy._managed_sleeping, set())

    def test_traffic_surge_wakes_only_owned_cell(self):
        self._sleep()
        wake = self.policy.decide(report(3, off=("gnb-2", "gnb-3"), traffic=2.0))
        self.assertEqual(wake, [
            {"action": "cell_power", "cell": "gnb-3", "state": "on"}
        ])
        self.policy.observe_ack(wake[0], {"success": True})
        self.assertFalse(self.policy._managed_sleeping)

    def test_low_qos_triggers_recovery(self):
        self._sleep()
        wake = self.policy.decide(report(3, off=("gnb-3",), qos=64))
        self.assertEqual(wake[0]["cell"], "gnb-3")
        self.assertEqual(wake[0]["state"], "on")

    def test_never_overrides_hardware_fault(self):
        self._sleep()
        commands = self.policy.decide(report(3, faulted=("gnb-3",), traffic=3.0))
        self.assertEqual(commands, [])

    def test_incomplete_kpm_fails_closed(self):
        broken = report(1)
        broken["cells"][2].pop("connected_ues")
        self.assertEqual(self.policy.decide(broken), [])
        self.assertEqual(self.policy.decide(report(2)), [])
        self.assertEqual(len(self.policy.decide(report(3))), 1)

    def test_fast_tier_closed_loop_and_recovery(self):
        from ric_sim import RicSimulation
        from schema import NSGSimulationConfig
        cfg = NSGSimulationConfig.model_validate({
            "name": "Sprint4D energy test",
            "base_stations": [
                {"id": f"gnb-{i}", "name": f"Cell {i}",
                 "position": {"x": x, "y": 0, "z": 30},
                 "radio": {"band": {"label": "n77", "frequency_mhz": 3600,
                                    "bandwidth_mhz": 100}}}
                for i, x in ((1, 0), (2, 700), (3, 1400))
            ],
            "ue_groups": [{
                "id": "ue-test", "name": "UEs", "count": 2,
                "spawn_position": {"x": 150, "y": 100},
                "mobility": {"pattern": "pedestrian", "speed_mps": 1},
                "services": [{"slice_type": "eMBB", "qos_id": 9}],
            }],
            "settings": {"random_seed": 42, "report_interval_ms": 1000,
                         "shadowing_enabled": False},
        })
        sim = RicSimulation(cfg, window_s=1.0)
        before = sim.get_kpm_report()
        self.assertEqual(self.policy.decide(before), [])
        sim.tick()
        second = sim.get_kpm_report()
        sleep = self.policy.decide(second)
        self.assertEqual(len(sleep), 1)
        target = sleep[0]["cell"]
        self.assertEqual(target, "gnb-3")
        ack = sim.apply_control(sleep[0])
        self.assertTrue(ack["success"], ack)
        self.policy.observe_ack(sleep[0], ack)
        sim.tick()
        sleeping = sim.get_kpm_report()
        cell = next(c for c in sleeping["cells"] if c["id"] == target)
        self.assertFalse(cell["active"])
        self.assertEqual(cell["power_w"], 0)
        sim.inject_anomaly({"kind": "traffic_surge", "multiplier": 2.0})
        wake = self.policy.decide(sim.get_kpm_report())
        # Advance one fresh KPM tick before asking for recovery.
        if not wake:
            sim.tick()
            wake = self.policy.decide(sim.get_kpm_report())
        self.assertEqual(wake, [{"action": "cell_power", "cell": target, "state": "on"}])
        ack = sim.apply_control(wake[0])
        self.assertTrue(ack["success"])
        self.policy.observe_ack(wake[0], ack)
        sim.tick()
        awake = sim.get_kpm_report()
        restored = next(c for c in awake["cells"] if c["id"] == target)
        self.assertTrue(restored["active"])
        self.assertGreater(restored["power_w"], 0)
        print("PASS | Real Fast-tier KPM -> policy -> RC -> KPM -> surge -> wake")

if __name__ == "__main__":
    unittest.main(verbosity=2)

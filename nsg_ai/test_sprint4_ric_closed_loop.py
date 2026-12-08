"""Sprint 4A: deterministic Fast-tier RIC closed-loop regression tests.

These tests use an in-memory RIC session and simulation.
No database, live WebSocket, external engine or AI credentials are required.
"""

import asyncio
import unittest

from ric_session import RicSession
from schema import NSGSimulationConfig


def scenario():
    cfg = NSGSimulationConfig.model_validate({
        "name": "Sprint 4A - closed-loop verification",
        "base_stations": [{
            "id": "gnb-1",
            "name": "Primary cell",
            "position": {"x": 0, "y": 0, "z": 30},
            "radio": {
                "band": {
                    "label": "n77",
                    "frequency_mhz": 3600,
                    "bandwidth_mhz": 100,
                }
            },
        }],
        "ue_groups": [{
            "id": "ue-test",
            "name": "Closed-loop test UEs",
            "count": 2,
            "spawn_position": {"x": 150, "y": 100},
            "mobility": {"pattern": "pedestrian", "speed_mps": 1.0},
            "services": [{"slice_type": "eMBB", "qos_id": 9}],
        }],
        "settings": {
            "random_seed": 42,
            "report_interval_ms": 1000,
            "shadowing_enabled": False,
        },
    })

    second = cfg.base_stations[0].model_copy(deep=True)
    second.id = "gnb-2"
    second.name = "Secondary cell"
    second.position.x = 700
    cfg.base_stations.append(second)

    return cfg


class Observer:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


class RicClosedLoopTests(unittest.TestCase):

    def setUp(self):
        self.session = RicSession(scenario(), interval_s=1.0)
        self.sim = self.session.sim
        self.observer = Observer()

        # Capture broadcast messages without starting the live
        # asynchronous streaming task.
        self.session.clients[self.observer] = "observer"

    def control(self, command):
        return asyncio.run(
            self.session.apply_control(command, "test-xapp")
        )

    def anomaly(self, command):
        return asyncio.run(
            self.session.inject_anomaly(command, "operator")
        )

    def cell(self, report, cell_id):
        return next(
            c for c in report["cells"] if c["id"] == cell_id
        )

    def test_01_cell_sleep_changes_next_kpm(self):
        before = self.sim.get_kpm_report()
        original = self.cell(before, "gnb-2")

        self.assertTrue(original["active"])
        self.assertGreater(original["power_w"], 0)

        ack = self.control({
            "action": "cell_power",
            "cell": "gnb-2",
            "state": "off",
        })

        self.assertTrue(ack["success"], ack)

        self.sim.tick()
        after = self.sim.get_kpm_report()
        sleeping = self.cell(after, "gnb-2")

        self.assertFalse(sleeping["active"])
        self.assertEqual(sleeping["power_w"], 0)
        self.assertIn(
            "gnb-2", after["control_state"]["disabled_cells"]
        )
        self.assertGreater(after["tick"], before["tick"])

        print("PASS: Cell sleep is reflected in later KPM")

    def test_02_cell_wakeup_restores_kpm(self):
        self.control({
            "action": "cell_power",
            "cell": "gnb-2",
            "state": "off",
        })

        self.sim.tick()
        self.assertFalse(
            self.cell(self.sim.get_kpm_report(), "gnb-2")["active"]
        )

        ack = self.control({
            "action": "cell_power",
            "cell": "gnb-2",
            "state": "on",
        })

        self.assertTrue(ack["success"])

        self.sim.tick()
        after = self.sim.get_kpm_report()
        awake = self.cell(after, "gnb-2")

        self.assertTrue(awake["active"])
        self.assertGreater(awake["power_w"], 0)

        print("PASS: Cell wakeup restores active KPM")

    def test_03_handover_changes_serving_cell(self):
        before = self.sim.get_kpm_report()
        original = before["ue_groups"][0]["serving_cell"]

        self.assertIn(original, ("gnb-1", "gnb-2"))

        target = (
            "gnb-2" if original == "gnb-1" else "gnb-1"
        )

        ack = self.control({
            "action": "handover",
            "ue_group": "ue-test",
            "target_cell": target,
        })

        self.assertTrue(ack["success"], ack)

        self.sim.tick()
        after = self.sim.get_kpm_report()

        self.assertEqual(
            after["ue_groups"][0]["serving_cell"], target
        )
        self.assertEqual(
            after["control_state"]["forced_serving"]["ue-test"],
            target,
        )

        print("PASS: Handover changes the serving cell")

    def test_04_fault_cannot_be_overridden_by_xapp(self):
        ack = self.anomaly({
            "kind": "cell_fault",
            "cell": "gnb-2",
        })

        self.assertTrue(ack["success"])

        # xApp requests ON, but a real fault must remain.
        self.control({
            "action": "cell_power",
            "cell": "gnb-2",
            "state": "on",
        })

        self.sim.tick()
        after = self.sim.get_kpm_report()
        faulted = self.cell(after, "gnb-2")

        self.assertTrue(faulted["faulted"])
        self.assertFalse(faulted["active"])
        self.assertEqual(faulted["power_w"], 0)

        repaired = self.anomaly({
            "kind": "clear_fault",
            "cell": "gnb-2",
        })

        self.assertTrue(repaired["success"])

        self.sim.tick()
        restored = self.sim.get_kpm_report()

        self.assertTrue(
            self.cell(restored, "gnb-2")["active"]
        )

        print("PASS: Fault requires operator repair")

    def test_05_bad_control_is_rejected_and_logged(self):
        before = self.sim.get_kpm_report()["control_state"]

        ack = self.control({
            "action": "handover",
            "ue_group": "ue-test",
            "target_cell": "nonexistent-cell",
        })

        self.assertFalse(ack["success"])

        after = self.sim.get_kpm_report()["control_state"]
        self.assertEqual(before, after)

        events = [
            m for m in self.observer.messages
            if m.get("type") == "control_event"
        ]

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source"], "test-xapp")
        self.assertFalse(events[0]["ack"]["success"])

        print("PASS: Invalid control rejected and observable")


if __name__ == "__main__":
    unittest.main(verbosity=2)

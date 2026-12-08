"""Sprint 4E: a real external guarded xApp over isolated TCP/WebSocket.

Test-only FastAPI server. SQLite :memory:, loopback, no external network.
"""

from __future__ import annotations

import os
os.environ["NSG_AUTH_REQUIRED"] = "0"
os.environ["NSG_DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["OPENROUTER_API_KEY"] = ""
os.environ["NSG_AUTH_SECRET"] = "isolated-4e-only"

import asyncio
import json
import socket
import unittest
from contextlib import asynccontextmanager

import uvicorn
import websockets

import main
from guarded_energy_connector import GuardedEnergyConnector
from schema import NSGSimulationConfig


def scenario():
    cfg = NSGSimulationConfig.model_validate({
        "name": "Sprint4E guarded xApp integration",
        "base_stations": [
            {"id": f"gnb-{i}", "name": f"Cell {i}",
             "position": {"x": x, "y": 0, "z": 30},
             "radio": {"band": {"label": "n77", "frequency_mhz": 3600,
                                "bandwidth_mhz": 100}}}
            for i, x in ((1, 0), (2, 700), (3, 900))
        ],
        "ue_groups": [{
            "id": "ue-test", "name": "UEs", "count": 2,
            "spawn_position": {"x": 150, "y": 100},
            "mobility": {"pattern": "pedestrian", "speed_mps": 1},
            "services": [{"slice_type": "eMBB", "qos_id": 9}],
        }],
        "settings": {"random_seed": 42, "report_interval_ms": 200,
                     "shadowing_enabled": False},
    })
    return cfg.model_dump(mode="json")


async def receive_match(ws, kind, predicate=lambda _x: True, timeout=12):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        msg = json.loads(await asyncio.wait_for(
            ws.recv(), timeout=max(0.001, deadline - loop.time())))
        if msg.get("type") == "error":
            raise AssertionError(msg)
        if msg.get("type") == kind and predicate(msg):
            return msg
    raise AssertionError(f"Timed out waiting for {kind}")


class GuardedConnectorE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(128)
        self.listener.setblocking(False)
        port = self.listener.getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws/e2"
        self.server = uvicorn.Server(uvicorn.Config(
            main.app, host="127.0.0.1", port=port, lifespan="off",
            access_log=False, log_level="error"))
        self.task = asyncio.create_task(self.server.serve(sockets=[self.listener]))
        for _ in range(100):
            if self.server.started:
                break
            if self.task.done():
                await self.task
                self.fail("Temporary server exited")
            await asyncio.sleep(0.02)
        self.assertTrue(self.server.started)

    async def asyncTearDown(self):
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.task, timeout=8)
        finally:
            self.listener.close()
        for _ in range(30):
            if not main.ric_manager.sessions:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(main.ric_manager.sessions, {})

    @asynccontextmanager
    async def browser(self):
        async with websockets.connect(self.url, proxy=None, open_timeout=5) as ws:
            await ws.send(json.dumps({"config": scenario(), "label": "browser"}))
            created = await receive_match(ws, "session")
            yield ws, created["session_id"]

    async def test_01_join_uses_existing_session_and_kpm(self):
        async with self.browser() as (browser, sid):
            connector = GuardedEnergyConnector(sid, url=self.url)
            result = await asyncio.wait_for(connector.run(max_kpm=4), timeout=12)
            self.assertGreaterEqual(result["kpm"], 4)
            self.assertGreaterEqual(result["accepted"], 1)
            self.assertEqual(result["rejected"], 0)
            self.assertFalse(result["owned_sleeping"])
            print("PASS | External connector uses same RIC session and handles ACK")

    async def test_02_sleeps_then_recovers_after_traffic_surge(self):
        async with self.browser() as (browser, sid):
            connector = GuardedEnergyConnector(sid, url=self.url)
            task = asyncio.create_task(connector.run())
            try:
                sleep = await receive_match(
                    browser, "control_event",
                    lambda m: m.get("source") == connector.label
                    and m.get("command", {}).get("state") == "off",
                    timeout=12,
                )
                self.assertTrue(sleep["ack"]["success"])
                self.assertEqual(sleep["command"]["cell"], "gnb-3")
                await receive_match(browser, "kpm", lambda m:
                    "gnb-3" in m["control_state"]["disabled_cells"]
                    and not next(c for c in m["cells"] if c["id"] == "gnb-3")["active"])
                await browser.send(json.dumps({
                    "inject": {"kind": "traffic_surge", "multiplier": 2.0}}))
                ack = await receive_match(browser, "inject_ack")
                self.assertTrue(ack["success"])
                wake = await receive_match(
                    browser, "control_event",
                    lambda m: m.get("source") == connector.label
                    and m.get("command", {}).get("state") == "on",
                    timeout=12,
                )
                self.assertTrue(wake["ack"]["success"])
                after = await receive_match(browser, "kpm", lambda m:
                    next(c for c in m["cells"] if c["id"] == "gnb-3")["active"]
                    and "gnb-3" not in m["control_state"]["disabled_cells"])
                self.assertGreaterEqual(after["anomalies"]["demand_multiplier"], 2)
                print("PASS | Real WS KPM -> sleep -> control ACK -> surge -> wake -> KPM")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_03_never_wakes_cell_owned_by_operator(self):
        async with self.browser() as (browser, sid):
            await browser.send(json.dumps({
                "action": "cell_power", "cell": "gnb-3", "state": "off"}))
            ack = await receive_match(browser, "control_ack",
                                      lambda m: m.get("action") == "cell_power")
            self.assertTrue(ack["success"])
            connector = GuardedEnergyConnector(sid, url=self.url)
            result = await asyncio.wait_for(connector.run(max_kpm=5), timeout=12)
            self.assertEqual(result["accepted"], 0)
            self.assertFalse(result["owned_sleeping"])
            current = await receive_match(browser, "kpm", lambda m:
                "gnb-3" in m["control_state"]["disabled_cells"])
            self.assertFalse(next(c for c in current["cells"]
                                  if c["id"] == "gnb-3")["active"])
            print("PASS | Existing operator-controlled sleep is untouched")

    async def test_04_unknown_session_is_rejected(self):
        connector = GuardedEnergyConnector("deadbeef", url=self.url)
        with self.assertRaisesRegex(RuntimeError, "session rejected"):
            await asyncio.wait_for(connector.run(max_kpm=1), timeout=5)
        print("PASS | Unknown RIC session rejected without creating another")

    def test_05_rejects_insecure_remote_or_slow_tier(self):
        with self.assertRaises(ValueError):
            GuardedEnergyConnector("deadbeef", url="ws://example.com/ws/e2")
        with self.assertRaises(ValueError):
            GuardedEnergyConnector("deadbeef", url="ws://127.0.0.1:8000/ws/e2-real")
        with self.assertRaises(ValueError):
            GuardedEnergyConnector("invalid", url=self.url)
        print("PASS | Remote plaintext, wrong endpoint and invalid ID rejected")


if __name__ == "__main__":
    unittest.main(verbosity=2)
"""Sprint 4F: monotonic KPM gating, ACK watchdog, and measured recovery.

All network tests use an ephemeral loopback listener inside a --network none
container. No production backend, database, or AI service is accessed.
"""

from __future__ import annotations

import os
os.environ["NSG_AUTH_REQUIRED"] = "0"
os.environ["NSG_DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["OPENROUTER_API_KEY"] = ""
os.environ["NSG_AUTH_SECRET"] = "isolated-sprint4f-test-only"

import asyncio
import json
import socket
import unittest
from contextlib import asynccontextmanager

import uvicorn
import websockets

from guarded_energy_connector import GuardedEnergyConnector
from ric_observability import RicTelemetry

def scenario():
    from schema import NSGSimulationConfig
    return NSGSimulationConfig.model_validate({
        "name": "Sprint4F guarded controller observability",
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
    }).model_dump(mode="json")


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


def sample_kpm(tick: int) -> dict:
    return {
        "type": "kpm", "tick": tick,
        "cells": [
            {"id": "gnb-1", "active": True, "faulted": False,
             "connected_ues": 2, "prb_used_pct": 20},
            {"id": "gnb-2", "active": True, "faulted": False,
             "connected_ues": 1, "prb_used_pct": 15},
            {"id": "gnb-3", "active": True, "faulted": False,
             "connected_ues": 0, "prb_used_pct": 0},
        ],
        "slices": [],
        "anomalies": {"demand_multiplier": 1.0},
        "control_state": {"disabled_cells": []},
    }


class TelemetryUnitTests(unittest.TestCase):
    def test_01_duplicate_old_invalid_and_skipped_kpm(self):
        t = RicTelemetry()
        self.assertTrue(t.accept_kpm({"tick": 1}, 0.0, 0.5))
        self.assertFalse(t.accept_kpm({"tick": 1}, 0.1, 0.5))
        self.assertFalse(t.accept_kpm({"tick": 0}, 0.2, 0.5))
        self.assertFalse(t.accept_kpm({"tick": True}, 0.2, 0.5))
        self.assertTrue(t.accept_kpm({"tick": 3}, 0.25, 0.5))
        m = t.report()["kpm"]
        self.assertEqual(m["received"], 5)
        self.assertEqual(m["accepted"], 2)
        self.assertEqual(m["duplicate_or_old"], 2)
        self.assertEqual(m["invalid"], 1)
        self.assertEqual(m["missing_ticks"], 1)

    def test_02_receive_gap_rejected_then_recovers(self):
        t = RicTelemetry()
        self.assertTrue(t.accept_kpm({"tick": 0}, 0.0, 0.4))
        self.assertFalse(t.accept_kpm({"tick": 1}, 0.8, 0.4))
        self.assertTrue(t.accept_kpm({"tick": 2}, 0.9, 0.4))
        m = t.report()["kpm"]
        self.assertEqual(m["gap_rejected"], 1)
        self.assertEqual(m["accepted"], 2)
        self.assertEqual(m["max_receive_gap_ms"], 800.0)

    def test_03_control_quantiles_and_no_identifiers(self):
        t = RicTelemetry()
        t.record_ack(0, 0.010, True)
        t.record_ack(0, 0.030, True)
        t.record_ack(0, 0.080, False)
        m = t.report()
        self.assertEqual(m["control"]["acked"], 2)
        self.assertEqual(m["control"]["rejected"], 1)
        self.assertEqual(m["control"]["ack_latency_ms_p50"], 30.0)
        self.assertEqual(m["control"]["ack_latency_ms_p95"], 80.0)
        self.assertNotIn("token", json.dumps(m).lower())
        self.assertNotIn("session_id", m)

    def test_04_recovery_from_trigger_kpm_to_restored_kpm(self):
        t = RicTelemetry()
        report = {"anomalies": {"demand_multiplier": 2},
                  "cells": [{"id": "gnb-3", "active": False, "faulted": False}]}
        t.note_recovery(report, {"gnb-3"}, 4.0, 1.5)
        self.assertTrue(t.report()["recovery"]["pending"])
        report["cells"][0]["active"] = True
        t.note_recovery(report, set(), 4.250, 1.5)
        self.assertEqual(t.report()["recovery"]["samples"], 1)
        self.assertEqual(t.report()["recovery"]["trigger_to_restored_kpm_ms_p50"], 250.0)


class FakeWebSocketTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def fake_server(self, handler):
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            yield f"ws://127.0.0.1:{port}/ws/e2"

    async def test_05_ack_timeout_never_blindly_retries(self):
        commands = []
        async def handler(ws):
            first = json.loads(await ws.recv())
            self.assertEqual(first["join"], "deadbeef")
            await ws.send(json.dumps(sample_kpm(0)))
            await ws.send(json.dumps(sample_kpm(1)))
            try:
                while True:
                    commands.append(json.loads(await ws.recv()))
            except websockets.exceptions.ConnectionClosed:
                pass

        async with self.fake_server(handler) as url:
            c = GuardedEnergyConnector("deadbeef", url=url,
                                       ack_timeout_s=0.15, kpm_timeout_s=1.0)
            with self.assertRaisesRegex(RuntimeError, "ACK timeout"):
                await asyncio.wait_for(c.run(), 3)
            self.assertEqual(c.telemetry.ack_timeouts, 1)
            self.assertEqual(len(commands), 1)
            self.assertEqual(commands[0]["state"], "off")
            self.assertEqual(c.acked, 0)
            self.assertFalse(c.policy._managed_sleeping)

    async def test_06_kpm_stall_suspends_controller(self):
        commands = []
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps(sample_kpm(0)))
            try:
                while True:
                    commands.append(await ws.recv())
            except websockets.exceptions.ConnectionClosed:
                pass

        async with self.fake_server(handler) as url:
            c = GuardedEnergyConnector("deadbeef", url=url,
                                       kpm_timeout_s=0.15, ack_timeout_s=1.0)
            with self.assertRaisesRegex(RuntimeError, "KPM stream stalled"):
                await asyncio.wait_for(c.run(), 3)
            self.assertEqual(c.telemetry.kpm_timeouts, 1)
            self.assertEqual(commands, [])

    async def test_07_duplicate_kpm_cannot_trigger_sleep(self):
        commands = []
        async def handler(ws):
            await ws.recv()
            await ws.send(json.dumps(sample_kpm(0)))
            await ws.send(json.dumps(sample_kpm(0)))
            # Should remain only one idle observation so far; if a sleep
            # arrives here the duplicate was wrongly treated as fresh.
            await asyncio.sleep(0.03)
            await ws.send(json.dumps(sample_kpm(1)))
            try:
                command = json.loads(await asyncio.wait_for(ws.recv(), timeout=1))
                commands.append(command)
                await ws.send(json.dumps({"type": "control_ack", "action": "cell_power",
                                          "success": True, "detail": "ok"}))
                await asyncio.sleep(0.05)
            except asyncio.TimeoutError:
                pass

        async with self.fake_server(handler) as url:
            c = GuardedEnergyConnector("deadbeef", url=url)
            result = await asyncio.wait_for(c.run(max_kpm=3), 3)
            self.assertEqual(result["metrics"]["kpm"]["duplicate_or_old"], 1)
            self.assertEqual(result["metrics"]["kpm"]["accepted"], 2)
            self.assertEqual(len(commands), 1)
            self.assertGreaterEqual(result["metrics"]["control"]["ack_samples"], 1)


class LiveRICMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Import only after isolation environment has been configured above.
        import main
        self.main = main
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(128)
        self.listener.setblocking(False)
        port = self.listener.getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws/e2"
        self.server = uvicorn.Server(uvicorn.Config(
            main.app, host="127.0.0.1", port=port, lifespan="off",
            access_log=False, log_level="error"))
        self.server_task = asyncio.create_task(
            self.server.serve(sockets=[self.listener]))
        for _ in range(120):
            if self.server.started:
                break
            if self.server_task.done():
                await self.server_task
                self.fail("Temporary server stopped")
            await asyncio.sleep(0.02)
        self.assertTrue(self.server.started)

    async def asyncTearDown(self):
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.server_task, timeout=8)
        finally:
            self.listener.close()
        for _ in range(30):
            if not self.main.ric_manager.sessions:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.main.ric_manager.sessions, {})

    async def test_08_real_websocket_measures_ack_and_recovery(self):
        async with websockets.connect(self.url, proxy=None, open_timeout=5) as browser:
            await browser.send(json.dumps({"config": scenario(), "label": "browser"}))
            created = await receive_match(browser, "session")
            c = GuardedEnergyConnector(created["session_id"], url=self.url)
            task = asyncio.create_task(c.run())
            try:
                sleep = await receive_match(
                    browser, "control_event", lambda m: m.get("source") == c.label
                    and m.get("command", {}).get("state") == "off", timeout=12)
                self.assertTrue(sleep["ack"]["success"])
                await receive_match(browser, "kpm", lambda m:
                                    "gnb-3" in m["control_state"]["disabled_cells"])
                await browser.send(json.dumps({"inject": {"kind": "traffic_surge", "multiplier": 2}}))
                await receive_match(browser, "inject_ack")
                wake = await receive_match(browser, "control_event", lambda m:
                                           m.get("source") == c.label
                                           and m.get("command", {}).get("state") == "on", timeout=12)
                self.assertTrue(wake["ack"]["success"])
                await receive_match(browser, "kpm", lambda m:
                                    "gnb-3" not in m["control_state"]["disabled_cells"])
                for _ in range(20):
                    if c.telemetry.recovery_ms:
                        break
                    await asyncio.sleep(0.04)
                metrics = c.telemetry.report()
                self.assertGreaterEqual(metrics["control"]["ack_samples"], 2)
                self.assertGreaterEqual(metrics["recovery"]["samples"], 1)
                self.assertIsNotNone(metrics["control"]["ack_latency_ms_p95"])
                self.assertGreaterEqual(metrics["recovery"]["trigger_to_restored_kpm_ms_p95"], 0)
                print("SPRINT4F_METRICS_JSON=" + json.dumps(metrics, sort_keys=True))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    if not result.result.wasSuccessful():
        raise SystemExit(1)
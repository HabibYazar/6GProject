"""Sprint 4B: real TCP/WebSocket closed-loop integration tests.

Runs a separate temporary FastAPI server bound to loopback.
Never connects to production PostgreSQL, Open WebUI or an external LLM.
"""

import os

# Set isolation BEFORE importing the application or its database module.
os.environ["NSG_AUTH_REQUIRED"] = "0"
os.environ["NSG_DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["OPENROUTER_API_KEY"] = ""
os.environ["NSG_AUTH_SECRET"] = "isolated-sprint4b-test-only"

import asyncio
import json
import socket
import unittest
from contextlib import asynccontextmanager

import uvicorn
import websockets

import main
from test_sprint2_simulation import example_config


def scenario():
    cfg = example_config(42)
    cfg.settings.report_interval_ms = 200

    second = cfg.base_stations[0].model_copy(deep=True)
    second.id = "gnb-2"
    second.name = "Secondary cell"
    second.position.x = 700

    cfg.base_stations.append(second)
    return cfg.model_dump(mode="json")


async def receive_type(ws, kind, condition=None, timeout=10):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    while loop.time() < deadline:
        remaining = deadline - loop.time()

        raw = await asyncio.wait_for(
            ws.recv(), timeout=max(0.001, remaining)
        )
        msg = json.loads(raw)

        if msg.get("type") == "error":
            raise AssertionError(f"WebSocket error: {msg}")

        if msg.get("type") != kind:
            continue

        if condition is None or condition(msg):
            return msg

    raise AssertionError(f"Timed out waiting for {kind}")


def cell(report, identifier):
    return next(
        c for c in report["cells"] if c["id"] == identifier
    )


class Sprint4WebSocketTests(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        # Real TCP listener, but available only inside this process's
        # container. The operating system chooses an unused port.
        self.listener = socket.socket(
            socket.AF_INET, socket.SOCK_STREAM
        )
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(128)
        self.listener.setblocking(False)

        port = self.listener.getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/ws/e2"

        self.server = uvicorn.Server(
            uvicorn.Config(
                main.app,
                host="127.0.0.1",
                port=port,
                lifespan="off",
                access_log=False,
                log_level="error",
            )
        )

        self.server_task = asyncio.create_task(
            self.server.serve(sockets=[self.listener])
        )

        for _ in range(150):
            if self.server.started:
                break
            if self.server_task.done():
                await self.server_task
                self.fail("Temporary WebSocket server exited")
            await asyncio.sleep(0.02)

        self.assertTrue(
            self.server.started,
            "Temporary WebSocket server did not start"
        )

    async def asyncTearDown(self):
        self.server.should_exit = True

        try:
            await asyncio.wait_for(self.server_task, timeout=8)
        finally:
            self.listener.close()

        self.assertEqual(
            len(main.ric_manager.sessions), 0,
            "A temporary RIC session was not cleaned up"
        )

    @asynccontextmanager
    async def connected_pair(self):
        async with websockets.connect(
            self.url, open_timeout=5, close_timeout=2,
            proxy=None
        ) as browser:

            await browser.send(json.dumps({
                "config": scenario(),
                "label": "browser",
            }))

            created = await receive_type(browser, "session")
            session_id = created["session_id"]

            async with websockets.connect(
                self.url, open_timeout=5, close_timeout=2,
                proxy=None
            ) as xapp:

                await xapp.send(json.dumps({
                    "join": session_id,
                    "label": "sprint4-xapp",
                }))

                first_kpm = await receive_type(xapp, "kpm")

                yield browser, xapp, session_id, first_kpm

    async def test_01_shared_session_and_kpm(self):
        async with self.connected_pair() as (
            browser, xapp, session_id, first
        ):
            self.assertEqual(len(session_id), 8)
            self.assertEqual(len(first["cells"]), 2)
            self.assertIn("measurements", first)

            roster = await receive_type(
                browser,
                "roster",
                lambda msg: "sprint4-xapp" in msg["clients"],
            )

            self.assertIn("browser", roster["clients"])
            self.assertIn("sprint4-xapp", roster["clients"])

            print("PASS | Browser and xApp share one session")

    async def test_02_xapp_control_changes_next_kpm(self):
        async with self.connected_pair() as (
            browser, xapp, session_id, first
        ):
            before = await receive_type(browser, "kpm")

            await xapp.send(json.dumps({
                "action": "cell_power",
                "cell": "gnb-2",
                "state": "off",
            }))

            ack = await receive_type(
                xapp,
                "control_ack",
                lambda m: m.get("action") == "cell_power",
            )

            self.assertTrue(ack["success"], ack)

            event = await receive_type(
                browser,
                "control_event",
                lambda m: m.get("source") == "sprint4-xapp",
            )

            self.assertTrue(event["ack"]["success"])
            self.assertEqual(
                event["command"]["cell"], "gnb-2"
            )

            after = await receive_type(
                browser,
                "kpm",
                lambda m: (
                    m["tick"] > before["tick"]
                    and "gnb-2" in
                    m["control_state"]["disabled_cells"]
                ),
            )

            self.assertFalse(cell(after, "gnb-2")["active"])
            self.assertEqual(cell(after, "gnb-2")["power_w"], 0)

            print("PASS | xApp -> RC -> later KPM")

    async def test_03_xapp_handover_changes_serving_cell(self):
        async with self.connected_pair() as (
            browser, xapp, session_id, first
        ):
            original = first["ue_groups"][0]["serving_cell"]
            self.assertIn(original, ("gnb-1", "gnb-2"))

            target = (
                "gnb-2" if original == "gnb-1" else "gnb-1"
            )

            await xapp.send(json.dumps({
                "action": "handover",
                "ue_group": "ue-sprint2",
                "target_cell": target,
            }))

            ack = await receive_type(
                xapp,
                "control_ack",
                lambda m: m.get("action") == "handover",
            )

            self.assertTrue(ack["success"], ack)

            after = await receive_type(
                browser,
                "kpm",
                lambda m: (
                    m["tick"] > first["tick"]
                    and m["control_state"]["forced_serving"]
                        .get("ue-sprint2") == target
                    and m["ue_groups"][0]["serving_cell"] == target
                ),
            )

            self.assertEqual(
                after["ue_groups"][0]["serving_cell"], target
            )

            print("PASS | xApp handover affects live KPM")

    async def test_04_fault_resists_xapp_and_can_be_repaired(self):
        async with self.connected_pair() as (
            browser, xapp, session_id, first
        ):
            await browser.send(json.dumps({
                "inject": {
                    "kind": "cell_fault",
                    "cell": "gnb-2",
                }
            }))

            injected = await receive_type(
                browser, "inject_ack"
            )
            self.assertTrue(injected["success"])

            event = await receive_type(
                xapp, "anomaly_event"
            )
            self.assertEqual(
                event["command"]["kind"], "cell_fault"
            )

            await xapp.send(json.dumps({
                "action": "cell_power",
                "cell": "gnb-2",
                "state": "on",
            }))

            await receive_type(
                xapp,
                "control_ack",
                lambda m: m.get("action") == "cell_power",
            )

            faulty = await receive_type(
                browser,
                "kpm",
                lambda m: cell(m, "gnb-2")["faulted"],
            )

            self.assertFalse(
                cell(faulty, "gnb-2")["active"]
            )

            await browser.send(json.dumps({
                "inject": {
                    "kind": "clear_fault",
                    "cell": "gnb-2",
                }
            }))

            repaired_ack = await receive_type(
                browser,
                "inject_ack",
                lambda m: m.get("action") == "clear_fault",
            )
            self.assertTrue(repaired_ack["success"])

            repaired = await receive_type(
                browser,
                "kpm",
                lambda m: (
                    m["tick"] > faulty["tick"]
                    and cell(m, "gnb-2")["active"]
                    and not cell(m, "gnb-2")["faulted"]
                ),
            )

            self.assertTrue(cell(repaired, "gnb-2")["active"])

            print("PASS | Fault recovery across WebSocket")

    async def test_05_invalid_control_does_not_break_session(self):
        async with self.connected_pair() as (
            browser, xapp, session_id, first
        ):
            await xapp.send(json.dumps({
                "action": "handover",
                "ue_group": "ue-sprint2",
                "target_cell": "missing-cell",
            }))

            ack = await receive_type(
                xapp,
                "control_ack",
                lambda m: m.get("action") == "handover",
            )

            self.assertFalse(ack["success"])

            event = await receive_type(
                browser,
                "control_event",
                lambda m: m.get("source") == "sprint4-xapp",
            )

            self.assertFalse(event["ack"]["success"])

            after = await receive_type(
                browser,
                "kpm",
                lambda m: m["tick"] > first["tick"],
            )

            self.assertEqual(
                after["control_state"]["forced_serving"], {}
            )

            print("PASS | Invalid command rejected; stream survives")


if __name__ == "__main__":
    unittest.main(verbosity=2)

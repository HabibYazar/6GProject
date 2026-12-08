"""Integration regression checks for Nehir's KPM health contribution.

No live database, engine, remote network or LLM is required.
Run inside the repo's backend image with an isolated Python process.
"""
from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ["NSG_DATABASE_URL"] = "sqlite+pysqlite:///:memory:"
os.environ["NSG_AUTH_REQUIRED"] = "0"
os.environ["NSG_AUTH_SECRET"] = "isolated-nehir-kpm-tests"
os.environ["OPENROUTER_API_KEY"] = ""

from fastapi.testclient import TestClient

import kpm_health
import main
import tier_b
from test_sprint2_simulation import example_config


class KPMHealthIntegrationTests(unittest.TestCase):

    def test_01_wrapped_counter_dropped(self):
        kept, dropped = kpm_health.clean_samples(
            "DRB.BufferSize.Qos", [4_294_966_948, 100, 200]
        )
        self.assertEqual(kept, [100, 200])
        self.assertEqual(dropped, 1)

    def test_02_known_counter_caveat_without_drops(self):
        self.assertIn("DRB.UEThpDl", kpm_health.caveats_for(
            ["DRB.UEThpDl"]))
        self.assertEqual(
            kpm_health.clean_samples("DRB.UEThpDl", [100, 200]),
            ([100, 200], 0),
        )

    def test_03_fast_tier_reports_frame_health(self):
        cfg = example_config(42)
        params = main.nsoran_params(cfg)
        frames = tier_b.frames(params, 2)
        self.assertEqual(len(frames), 2)
        for frame in frames:
            self.assertIn("metric_health", frame)
            self.assertIn("measurements", frame)
            self.assertEqual(frame["tier"], "B")
            for name, info in (frame["metric_health"] or {}).items():
                self.assertGreaterEqual(info["dropped"], 0)
                self.assertTrue(info["dropped"] or info["caveats"])
                if info.get("all_dropped"):
                    self.assertNotIn(name, frame["measurements"])

    def test_04_aggregate_fast_tier_health(self):
        cfg = example_config(42)
        fake_frames = [
            {"sim_t": 1.0, "metric_health": {
                "DRB.BufferSize.Qos": {
                    "dropped": 1, "caveats": {"DRB.BufferSize.Qos": "wrapped"}
                }}},
            {"sim_t": 2.0, "metric_health": {
                "DRB.BufferSize.Qos": {
                    "dropped": 2, "all_dropped": True,
                    "caveats": {"DRB.BufferSize.Qos": "wrapped"}
                }}},
        ]
        with patch("tier_b.frames", return_value=fake_frames), \
             patch("tier_b.faults_firing", return_value=[]), \
             patch("nsoran_live._rate_of_imsi_map", return_value={}):
            res = asyncio.run(main._run_fast_tier(cfg, {}, 2))
        h = res["metric_health"]["DRB.BufferSize.Qos"]
        self.assertEqual(h["dropped"], 3)
        self.assertEqual(h["all_dropped_frames"], 1)
        self.assertEqual(res["status"], "done")

    def test_05_fast_summary_persists_health(self):
        cfg = example_config(42)
        rid = "isolated-kpm-fast"
        health = {"RRU.PrbUsedDl": {
            "dropped": 0, "all_dropped_frames": 0,
            "caveats": {"RRU.PrbUsedDl": "underreported"}}}
        res = {
            "status": "done", "error": None, "frames": [{"tick": 0}],
            "n_frames": 1, "metric_health": health,
            "status_lines": [], "partitioned": False,
        }
        runs = {rid: {"started_at": "test", "requested": {},
                      "owner_id": None}}
        with patch.object(main, "_SIM_RUNS", runs), \
             patch.object(main, "_run_fast_tier", new_callable=AsyncMock,
                          return_value=res), \
             patch.object(main, "summarise_batch_frames",
                          return_value={"ticks": 1}), \
             patch.object(main.store, "save_run") as saved:
            asyncio.run(main._sim_job(rid, cfg, {}, 1, tier="fast"))
        self.assertEqual(saved.call_count, 1)
        self.assertEqual(saved.call_args.args[0]["summary"]["metric_health"],
                         health)
        self.assertEqual(runs[rid]["status"], "done")

    def test_06_slow_tier_does_not_claim_clean_health(self):
        cfg = example_config(42)
        rid = "isolated-kpm-slow"
        res = {
            "status": "done", "error": None, "frames": [{"tick": 0}],
            "n_frames": 1, "status_lines": [], "partitioned": False,
        }
        runs = {rid: {"started_at": "test", "requested": {},
                      "owner_id": None}}
        with patch.object(main, "_SIM_RUNS", runs), \
             patch.object(main, "run_batch_simulation", new_callable=AsyncMock,
                          return_value=res), \
             patch.object(main, "summarise_batch_frames",
                          return_value={"ticks": 1}), \
             patch.object(main.store, "save_run") as saved:
            asyncio.run(main._sim_job(rid, cfg, {}, 1, tier="slow"))
        self.assertEqual(saved.call_count, 1)
        self.assertNotIn("metric_health", saved.call_args.args[0]["summary"])

    def test_07_api_fast_tier_forwarding(self):
        cfg = example_config(42)
        with patch.object(main, "_SIM_RUNS", {}), \
             patch.object(main, "_close_ai_turn"), \
             patch.object(main, "_sim_job", new_callable=AsyncMock) as job:
            response = TestClient(main.app).post(
                "/sim/run?tier=fast&frames=4",
                json=cfg.model_dump(mode="json"),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["tier"], "fast")
        self.assertEqual(job.await_args.kwargs["tier"], "fast")

    def test_08_api_rejects_unknown_tier(self):
        cfg = example_config(42)
        response = TestClient(main.app).post(
            "/sim/run?tier=invalid",
            json=cfg.model_dump(mode="json"),
        )
        self.assertEqual(response.status_code, 422)

    def test_09_api_slow_is_default(self):
        cfg = example_config(42)
        with patch.object(main, "_SIM_RUNS", {}), \
             patch.object(main, "_close_ai_turn"), \
             patch.object(main, "_sim_job", new_callable=AsyncMock) as job:
            response = TestClient(main.app).post(
                "/sim/run?frames=4",
                json=cfg.model_dump(mode="json"),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["tier"], "slow")
        self.assertEqual(job.await_args.kwargs["tier"], "slow")


if __name__ == "__main__":
    unittest.main(verbosity=2)

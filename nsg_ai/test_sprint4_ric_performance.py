"""Sprint 4C: paired, reproducible RIC performance experiment.

Identical scenarios and seeds, separate simulation instances.
Baseline: no controls.
Treatment: an energy-saving xApp switches off one idle cell.

No database, network service, API key, or external engine is used.
"""

import math
import statistics
import unittest

from ric_sim import RicSimulation
from test_sprint2_simulation import example_config


SEEDS = (41, 42, 43)
WARMUP = 3
WINDOWS = 12
WINDOW_S = 1.0


def scenario(seed):
    cfg = example_config(seed)
    cfg.settings.report_interval_ms = 1000

    for number, x in ((2, 700), (3, 1400)):
        station = cfg.base_stations[0].model_copy(deep=True)
        station.id = f"gnb-{number}"
        station.name = f"Cell {number}"
        station.position.x = x
        station.position.y = 0
        cfg.base_stations.append(station)

    return cfg


def metric(report):
    energy_w = sum(float(c["power_w"]) for c in report["cells"])

    throughput = sum(
        float(c["throughput_mbps"]) for c in report["cells"]
    )

    embb = next(
        s for s in report["slices"] if s["slice"] == "eMBB"
    )

    return {
        "power_w": energy_w,
        "throughput_mbps": throughput,
        "qos": float(embb["qos_score"]),
    }


def summarize(reports):
    rows = [metric(r) for r in reports]

    return {
        "energy_j": round(
            sum(r["power_w"] * WINDOW_S for r in rows), 3
        ),
        "power_w_mean": round(
            statistics.mean(r["power_w"] for r in rows), 3
        ),
        "throughput_mbps_mean": round(
            statistics.mean(r["throughput_mbps"] for r in rows), 3
        ),
        "qos_mean": round(
            statistics.mean(r["qos"] for r in rows), 3
        ),
    }


def delta_percent(baseline, treatment):
    if baseline == 0:
        return None
    return (treatment - baseline) / baseline * 100.0


def paired_trial(seed):
    cfg = scenario(seed)

    baseline = RicSimulation(
        cfg.model_copy(deep=True), window_s=WINDOW_S
    )
    treatment = RicSimulation(
        cfg.model_copy(deep=True), window_s=WINDOW_S
    )

    # Advance both models through identical warm-up windows.
    for _ in range(WARMUP):
        baseline.get_kpm_report()
        treatment.get_kpm_report()
        baseline.tick()
        treatment.tick()

    before_baseline = baseline.get_kpm_report()
    before_treatment = treatment.get_kpm_report()

    same_start = (
        before_baseline["cells"] == before_treatment["cells"]
        and before_baseline["slices"] == before_treatment["slices"]
    )

    # The policy chooses a cell without any connected UEs.
    # Prefer the most distant idle cell in this fixed scenario.
    idle = [
        c for c in before_treatment["cells"]
        if c["active"] and c["connected_ues"] == 0
    ]

    if not idle:
        raise AssertionError(
            f"Seed {seed}: no idle cell; unsafe to sleep one"
        )

    chosen = next(
        (c for c in idle if c["id"] == "gnb-3"),
        idle[0],
    )

    cell_id = chosen["id"]

    # The baseline remains unchanged.
    ack = treatment.apply_control({
        "action": "cell_power",
        "cell": cell_id,
        "state": "off",
    })

    if not ack["success"]:
        raise AssertionError(f"RC rejected: {ack}")

    baseline_reports = []
    treatment_reports = []

    for _ in range(WINDOWS):
        baseline.tick()
        treatment.tick()

        b = baseline.get_kpm_report()
        t = treatment.get_kpm_report()

        baseline_reports.append(b)
        treatment_reports.append(t)

    return {
        "seed": seed,
        "chosen_cell": cell_id,
        "same_start": same_start,
        "baseline": summarize(baseline_reports),
        "treatment": summarize(treatment_reports),
        "baseline_reports": baseline_reports,
        "treatment_reports": treatment_reports,
    }


class Sprint4PerformanceTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.trials = [paired_trial(seed) for seed in SEEDS]

    def test_01_identical_initial_conditions(self):
        for trial in self.trials:
            self.assertTrue(
                trial["same_start"],
                f"Seed {trial['seed']} started differently",
            )

        print("PASS | Matched seeds and initial conditions")

    def test_02_control_applied_to_later_kpm(self):
        for trial in self.trials:
            chosen = trial["chosen_cell"]

            for report in trial["treatment_reports"]:
                cell = next(
                    c for c in report["cells"]
                    if c["id"] == chosen
                )

                self.assertFalse(cell["active"])
                self.assertEqual(cell["power_w"], 0)

                self.assertIn(
                    chosen,
                    report["control_state"]["disabled_cells"],
                )

        print("PASS | Energy control persists in KPM")

    def test_03_energy_saving_is_measured(self):
        for trial in self.trials:
            before = trial["baseline"]["energy_j"]
            after = trial["treatment"]["energy_j"]

            self.assertGreater(before, 0)
            self.assertLess(
                after, before,
                f"Seed {trial['seed']} did not save energy",
            )

        print("PASS | Energy saving verified across seeds")

    def test_04_service_metrics_are_valid(self):
        for trial in self.trials:
            for mode in ("baseline", "treatment"):
                values = trial[mode]

                self.assertTrue(all(
                    math.isfinite(value)
                    for value in values.values()
                ))

                self.assertGreaterEqual(
                    values["throughput_mbps_mean"], 0
                )

                self.assertGreaterEqual(values["qos_mean"], 0)
                self.assertLessEqual(values["qos_mean"], 100)

        print("PASS | Throughput and QoS measurements valid")

    def test_05_experiment_is_reproducible(self):
        original = next(
            t for t in self.trials if t["seed"] == 42
        )

        repeat = paired_trial(42)

        self.assertEqual(
            original["baseline"], repeat["baseline"]
        )
        self.assertEqual(
            original["treatment"], repeat["treatment"]
        )
        self.assertEqual(
            original["chosen_cell"], repeat["chosen_cell"]
        )

        print("PASS | Same seed reproduces the same measurements")


def print_results(trials):
    print("\n=== SPRINT 4C PERFORMANCE RESULTS ===")
    print(f"Seeds: {SEEDS}")
    print(f"Warm-up: {WARMUP} windows")
    print(f"Measurement: {WINDOWS} windows per seed")
    print("Policy: sleep one previously idle cell")

    totals = {}

    for mode in ("baseline", "treatment"):
        totals[mode] = {
            key: statistics.mean(
                trial[mode][key] for trial in trials
            )
            for key in (
                "energy_j",
                "power_w_mean",
                "throughput_mbps_mean",
                "qos_mean",
            )
        }

    b = totals["baseline"]
    t = totals["treatment"]

    print("\nMetric                  Baseline       xApp        Delta")
    print("-" * 64)

    for label, key, unit in (
        ("Energy", "energy_j", "J"),
        ("Mean power", "power_w_mean", "W"),
        ("Throughput", "throughput_mbps_mean", "Mbps"),
        ("QoS", "qos_mean", "points"),
    ):
        pct = delta_percent(b[key], t[key])
        change = f"{pct:+.2f}%" if pct is not None else "N/A"

        print(
            f"{label:<22}"
            f"{b[key]:>10.3f} {unit:<6}"
            f"{t[key]:>10.3f} {unit:<6}"
            f"{change:>9}"
        )

    for trial in trials:
        saved = (
            100.0 *
            (
                trial["baseline"]["energy_j"]
                - trial["treatment"]["energy_j"]
            )
            / trial["baseline"]["energy_j"]
        )

        print(
            f"Seed {trial['seed']}: "
            f"sleep={trial['chosen_cell']}, "
            f"energy saved={saved:.2f}%"
        )

    print("\nNOTE: Throughput and QoS changes are measurements,")
    print("not assumed improvements. The policy is a simple")
    print("single-action energy baseline, not a trained AI.")


if __name__ == "__main__":
    result = unittest.main(
        verbosity=2,
        exit=False,
    )

    if not result.result.wasSuccessful():
        raise SystemExit(1)

    print_results(Sprint4PerformanceTests.trials)

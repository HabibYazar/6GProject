"""The RL training kit must run on its own, outside this repository.

`GET /ric/training-kit` hands users a zip to train an agent locally. It used to
ship ric_sim.py without the modules ric_sim imports (partition_live, main,
window_model, ...), so the kit failed at its first import. This test unzips the
kit into an empty folder and drives the environment there, in a fresh
interpreter that cannot see nsg_ai/.
"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile

os.environ.setdefault("NSG_DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("NSG_AUTH_SECRET", "test-training-kit")

import main  # noqa: E402

_DRIVE = r"""
import sys
sys.path.insert(0, ".")
from nsg_ran_env import NsgRanEnv
env = NsgRanEnv(episode_steps=5)
obs, _ = env.reset(seed=1)
assert env.observation_space.contains(obs), "first observation out of space"
total = 0.0
for _ in range(5):
    obs, reward, terminated, truncated, info = env.step(env.action_space.sample())
    total += reward
assert truncated, "episode should end after episode_steps"
leaked = sorted(m for m in ("main", "fastapi", "sqlalchemy", "partition_live")
                if m in sys.modules)
assert not leaked, f"kit pulled in web-app modules: {leaked}"
print("KIT_OK", round(total, 3))
"""


class TrainingKitTests(unittest.TestCase):

    def _zip(self) -> zipfile.ZipFile:
        resp = main.training_kit()
        self.assertEqual(resp.media_type, "application/zip")
        return zipfile.ZipFile(io.BytesIO(resp.body))

    def test_zip_has_kit_files_and_every_module(self):
        names = set(self._zip().namelist())
        for f in ("nsg_ran_env.py", "train_example.py", "requirements.txt", "README.md"):
            self.assertIn(f, names)
        for f in main.TRAINING_KIT_MODULES:
            self.assertIn(f, names)

    def test_kit_runs_from_an_empty_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._zip().extractall(tmp)
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            proc = subprocess.run([sys.executable, "-I", "-c", _DRIVE], cwd=tmp,
                                  env=env, capture_output=True, text=True, timeout=300)
            self.assertEqual(proc.returncode, 0,
                             f"kit failed outside the repo:\n{proc.stderr[-3000:]}")
            self.assertIn("KIT_OK", proc.stdout)

    def test_main_still_exports_scenario_helpers(self):
        # Tools and tests call these through main; the move must not break them.
        for name in ("nsoran_params", "_ensure_outdoor", "_SCEN_CENTER", "_clamp"):
            self.assertTrue(hasattr(main, name), name)
        import scenario_params
        self.assertIs(main.nsoran_params, scenario_params.nsoran_params)


if __name__ == "__main__":
    unittest.main()

"""Regression checks for the hardware-free path from a fresh checkout."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
RESULT_FILES = (
    "summary.json", "trials.csv", "example_trace.csv", "outage_recovery.csv",
    "candidate_sensitivity.csv",
)


class PublicCheckoutTest(unittest.TestCase):
    def test_console_starts_with_example_mapping(self):
        with tempfile.TemporaryDirectory() as name:
            checkout = Path(name)
            shutil.copytree(
                ROOT / "console", checkout / "console",
                ignore=shutil.ignore_patterns("devices.json", "__pycache__"),
            )
            log_path = checkout / "console.log"
            launch = [sys.executable, "-B", "console/console.py", "run", "--simulation", "--port", "0"]
            with log_path.open("w", encoding="utf-8") as log:
                process = subprocess.Popen(launch, cwd=checkout, stdout=log, stderr=subprocess.STDOUT)
                try:
                    base = self.console_url(process, log_path)
                    with urlopen(base + "api/status", timeout=5) as response:
                        status = json.load(response)
                    self.assertEqual(status["execution_mode"], "simulation")
                    self.assertEqual({item["id"] for item in status["devices"]}, {"A", "B"})
                    for path in ("film", "graph", "camera", "validation", "scenarios"):
                        with self.subTest(path=path), urlopen(base + path, timeout=5) as response:
                            self.assertEqual(response.headers.get_content_type(), "text/html")
                    self.assertFalse((checkout / "private" / "runs").exists())
                    self.assertTrue(list((checkout / "private" / "simulated-runs").glob("*/central.sqlite3")))
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def console_url(self, process, log_path):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            output = log_path.read_text(encoding="utf-8", errors="replace")
            if match := re.search(r"^Console (http://127\.0\.0\.1:\d+/)", output, re.MULTILINE):
                return match[1]
            if process.poll() is not None:
                break
            time.sleep(0.05)
        self.fail(log_path.read_text(encoding="utf-8", errors="replace"))

    def test_simulation_rejects_hardware_commands(self):
        for flags in (("doctor",), ("deploy",), ("run", "--deploy")):
            with self.subTest(flags=flags):
                result = subprocess.run(
                    [sys.executable, "-B", "console/console.py", *flags, "--simulation"],
                    cwd=ROOT, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"--simulation supports run, resume, and export", result.stderr)

    def test_replay_matches_published_results(self):
        with tempfile.TemporaryDirectory() as name:
            result = subprocess.run(
                [sys.executable, "-B", "simulation/run_validation.py", "--output", name],
                cwd=ROOT, capture_output=True, timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            for filename in RESULT_FILES:
                with self.subTest(filename=filename):
                    published = ROOT / "simulation" / "results" / filename
                    self.assertTrue(published.read_bytes() == (Path(name) / filename).read_bytes(), filename)


if __name__ == "__main__":
    unittest.main()

"""Run the folded F1 monitor (r2) suite from monitor/_test."""
import os, subprocess, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class MonitorR2(unittest.TestCase):
    def test_scheduler_suite(self):
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", os.path.join(ROOT, "monitor", "_test"), "-q"],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_ui_logic(self):
        js = os.path.join(ROOT, "monitor", "_test", "ui.test.js")
        r = subprocess.run(["node", js], cwd=os.path.join(ROOT, "monitor"), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("passed", r.stdout.lower())

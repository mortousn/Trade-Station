#!/usr/bin/env python3
"""Unit tests for trade-risk monitor (stdlib only)."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "risk_monitor.py"
EXAMPLE_LIMITS = ROOT / "limits.json.example"
LIMITS_OK = ROOT / "fixtures" / "limits_ok.json"


class RiskMonitorTests(unittest.TestCase):
    def test_dry_run_exits_ok(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--dry-run", "--limits", str(LIMITS_OK)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_dry_run_writes_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--dry-run",
                    "--limits",
                    str(LIMITS_OK),
                    "--output-dir",
                    str(out),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            risk = json.loads((out / "risk.json").read_text(encoding="utf-8"))
            status = (out / "status.txt").read_text(encoding="utf-8").strip()
            self.assertEqual(risk["status"], "ok")
            self.assertTrue(status.startswith("OK"))
            self.assertIn("ts", risk)
            self.assertIn("checks", risk)

    def test_breach_drawdown(self):
        from risk_monitor import load_state, load_limits, run_checks
        from datetime import datetime, timezone

        limits = load_limits(EXAMPLE_LIMITS)
        state = load_state(ROOT / "fixtures" / "state_breach.json")
        checks, breaches, overall = run_checks(limits, state, datetime.now(timezone.utc))
        self.assertEqual(overall, "breach")
        self.assertIn("drawdown_pct", breaches)
        self.assertIn("daily_pnl_pct", breaches)


if __name__ == "__main__":
    unittest.main()
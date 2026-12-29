"""Contract tests for the stable Python/Bash control-plane default."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parent.parent


class StartupArchitectureTests(unittest.TestCase):
    def test_rust_watchdog_is_explicit_opt_in(self):
        main = (ROOT / "cmd" / "main").read_text(encoding="utf-8")
        self.assertIn('HERMES_FNOS_NATIVE_WATCHDOG:-0', main)
        self.assertIn('HERMES_FNOS_NATIVE_WATCHDOG:-0}\" = 1', main)
        self.assertNotIn('HERMES_FNOS_NATIVE_WATCHDOG:-1', main)

    def test_e2e_expectation_matches_default(self):
        e2e = (ROOT / "scripts" / "e2e_offline_test.sh").read_text(encoding="utf-8")
        self.assertIn('HERMES_FNOS_NATIVE_WATCHDOG:-0', e2e)

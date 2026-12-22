#!/usr/bin/env python3
"""Unit tests for scripts/sync_upstream.py and upstream sync workflows."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SYNC_PATH = ROOT / "scripts" / "sync_upstream.py"


def load_sync():
    spec = importlib.util.spec_from_file_location("hermes_fnos_sync_upstream", SYNC_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestSyncUpstream(unittest.TestCase):
    def test_fetch_latest_tag_falls_back_to_stable_semver_release(self) -> None:
        mod = load_sync()

        def fake_http_get(url: str) -> bytes:
            if url.endswith("/releases/latest"):
                return json.dumps({"tag_name": "canary.20261221-v1.0.9"}).encode("utf-8")
            return json.dumps([
                {"tag_name": "canary.20261221-v1.0.9", "draft": False, "prerelease": True},
                {"tag_name": "v1.0.9", "draft": True, "prerelease": False},
                {"tag_name": "v1.0.8", "draft": False, "prerelease": False},
            ]).encode("utf-8")

        with mock.patch.object(mod, "http_get", side_effect=fake_http_get):
            self.assertEqual(mod.fetch_latest_tag(), "v1.0.8")

    def test_four_part_local_version_compares_against_upstream_base(self) -> None:
        mod = load_sync()
        self.assertEqual(mod.parse_version_tuple("1.0.8.1"), (1, 0, 8))
        self.assertEqual(mod.parse_version_tuple("v1.0.8"), (1, 0, 8))
        self.assertGreater(mod.parse_version_tuple("1.0.9"), mod.parse_version_tuple("1.0.8.1"))

    def test_workflows_support_auto_sync_and_explicit_overwrite(self) -> None:
        sync_yml = (ROOT / ".github" / "workflows" / "sync-upstream.yml").read_text(encoding="utf-8")
        release_yml = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "0 */6 * * *"', sync_yml)
        self.assertIn("overwrite: ${{ inputs.force == true }}", sync_yml)
        self.assertIn("git tag -f", sync_yml)
        self.assertIn("gh release upload", release_yml)
        self.assertIn("--clobber", release_yml)
        self.assertIn("--allow-overwrite", release_yml)


if __name__ == "__main__":
    unittest.main()

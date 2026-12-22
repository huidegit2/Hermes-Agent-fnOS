#!/usr/bin/env python3
"""Unit tests for FnDepot External Source V2 compliance and fnpack.json updater."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
UPDATER_PATH = ROOT / "scripts" / "update_fnpack.py"


def load_updater():
    spec = importlib.util.spec_from_file_location("hermes_fnos_update_fnpack", UPDATER_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestFnDepotV2Spec(unittest.TestCase):
    def test_repo_fnpack_json_passes_strict_validation(self) -> None:
        mod = load_updater()
        errors = mod.validate_fnpack_file(ROOT / "fnpack.json", root=ROOT)
        self.assertEqual(errors, [], f"fnpack.json validation errors: {errors}")

        data = json.loads((ROOT / "fnpack.json").read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], "2")
        self.assertEqual(data["source_info"]["author"], "huidegit2")
        self.assertNotIn("id", data["source_info"])
        self.assertNotIn("details_updated_at", data["source_info"])

        app = data["apps"]["com.hermes.agent"]
        self.assertEqual(app["platform"], ["x86", "arm"])
        self.assertEqual(app["run_as"], "package")
        self.assertEqual(app["install_type"], "")
        self.assertIs(app["is_docker"], False)
        self.assertEqual(app["service_port"], "9120")
        self.assertEqual(app["maintainer"], "Nous Research")
        self.assertEqual(app["distributor"], "huidegit2")
        self.assertIn("1.0.6", app["releases"])
        self.assertIn("1.0.8", app["releases"])
        for ver in ("1.0.6", "1.0.8"):
            pkgs = app["releases"][ver]["packages"]
            self.assertEqual(set(pkgs.keys()), {"x86", "arm"})
            for arch in ("x86", "arm"):
                self.assertEqual(len(pkgs[arch]["sha256"]), 64)
                self.assertIs(type(pkgs[arch]["size"]), int)
                self.assertGreater(pkgs[arch]["size"], 1024 * 1024)

    def test_validator_rejects_fndepot_v2_violations(self) -> None:
        mod = load_updater()
        base = json.loads((ROOT / "fnpack.json").read_text(encoding="utf-8"))

        # schema_version must be exact string "2"
        bad_sv = copy.deepcopy(base)
        bad_sv["schema_version"] = 2
        self.assertTrue(mod.validate_fnpack_data(bad_sv, root=ROOT))

        # Forbidden official identity impersonation
        bad_author = copy.deepcopy(base)
        bad_author["source_info"]["author"] = "FnDepot"
        self.assertTrue(mod.validate_fnpack_data(bad_author, root=ROOT))

        # source_info.details_updated_at and source_info.id disallowed
        bad_src_fields = copy.deepcopy(base)
        bad_src_fields["source_info"]["id"] = "fake"
        bad_src_fields["source_info"]["details_updated_at"] = "2026-12-21T00:00:00+08:00"
        errs = mod.validate_fnpack_data(bad_src_fields, root=ROOT)
        self.assertGreaterEqual(len(errs), 2)

        # Invalid category or more than 2 categories
        bad_cat = copy.deepcopy(base)
        bad_cat["apps"]["com.hermes.agent"]["categories"] = ["全部"]
        self.assertTrue(mod.validate_fnpack_data(bad_cat, root=ROOT))
        bad_cat["apps"]["com.hermes.agent"]["categories"] = ["AI赋能", "编程开发", "系统工具"]
        self.assertTrue(mod.validate_fnpack_data(bad_cat, root=ROOT))

        # Invalid is_docker / install_type / run_as
        bad_flags = copy.deepcopy(base)
        bad_flags["apps"]["com.hermes.agent"]["is_docker"] = "false"
        bad_flags["apps"]["com.hermes.agent"]["install_type"] = "storage"
        bad_flags["apps"]["com.hermes.agent"]["run_as"] = "admin"
        self.assertGreaterEqual(len(mod.validate_fnpack_data(bad_flags, root=ROOT)), 3)

        # Uncovered platform or illegal arch key
        bad_arch = copy.deepcopy(base)
        del bad_arch["apps"]["com.hermes.agent"]["releases"]["1.0.8"]["packages"]["arm"]
        self.assertTrue(mod.validate_fnpack_data(bad_arch, root=ROOT))
        bad_arch["apps"]["com.hermes.agent"]["releases"]["1.0.8"]["packages"]["universal"] = {
            "download_url": "https://example.com/app.fpk",
        }
        self.assertTrue(mod.validate_fnpack_data(bad_arch, root=ROOT))

        # Invalid URL scheme or embedded credentials
        bad_url = copy.deepcopy(base)
        bad_url["apps"]["com.hermes.agent"]["releases"]["1.0.8"]["packages"]["x86"]["download_url"] = (
            "https://user:pass@example.com/a.fpk"
        )
        self.assertTrue(mod.validate_fnpack_data(bad_url, root=ROOT))

    def test_update_release_computes_hashes_and_enforces_immutability(self) -> None:
        mod = load_updater()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Prepare minimal repo files so relative URLs and manifest checks succeed
            for name in ("manifest", "README.md", "ICON_256.PNG", "fnpack.json"):
                dst = td_path / name
                dst.write_bytes((ROOT / name).read_bytes())
            (td_path / "config").mkdir()
            (td_path / "config" / "privilege").write_bytes((ROOT / "config" / "privilege").read_bytes())
            (td_path / "CHANGELOG.md").write_text(
                "# 更新日志\n\n## [99.0.0-1] - 2026-12-22\n\n- 同步上游 v99.0.0\n- 修复若干问题\n",
                encoding="utf-8",
            )

            assets = td_path / "release-assets"
            assets.mkdir()
            x86_bytes = b"fake-x86-fpk-content-99.0.0-1"
            arm_bytes = b"fake-arm-fpk-content-99.0.0-1"
            (assets / "com.hermes.agent-slim-x86_64.fpk").write_bytes(x86_bytes)
            (assets / "com.hermes.agent-slim-arm64.fpk").write_bytes(arm_bytes)

            updated = mod.update_release(
                td_path / "fnpack.json",
                "99.0.0-1",
                assets,
                updated_at="2026-12-22T10:00:00+08:00",
                root=td_path,
            )
            rel = updated["apps"]["com.hermes.agent"]["releases"]["99.0.0-1"]
            self.assertEqual(rel["packages"]["x86"]["size"], len(x86_bytes))
            self.assertEqual(rel["packages"]["x86"]["sha256"], hashlib.sha256(x86_bytes).hexdigest())
            self.assertEqual(rel["packages"]["arm"]["size"], len(arm_bytes))
            self.assertEqual(rel["packages"]["arm"]["sha256"], hashlib.sha256(arm_bytes).hexdigest())
            self.assertIn("同步上游 v99.0.0", rel["changelog"])
            self.assertEqual(list(updated["apps"]["com.hermes.agent"]["releases"].keys())[-1], "99.0.0-1")
            self.assertEqual(updated["apps"]["com.hermes.agent"]["details_updated_at"], "2026-12-22T10:00:00+08:00")
            self.assertEqual(mod.validate_fnpack_file(td_path / "fnpack.json", root=td_path), [])

            # Immutability: modifying an existing version without --allow-overwrite must fail
            (assets / "com.hermes.agent-slim-x86_64.fpk").write_bytes(b"mutated-x86-fpk")
            with self.assertRaises(RuntimeError):
                mod.update_release(td_path / "fnpack.json", "99.0.0-1", assets, root=td_path)


if __name__ == "__main__":
    unittest.main()

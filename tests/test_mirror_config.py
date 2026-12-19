import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestWizardConfigJSON(unittest.TestCase):
    def test_install_and_upgrade_json(self):
        install = json.loads((ROOT / "wizard" / "install").read_text(encoding="utf-8"))
        config = json.loads((ROOT / "wizard" / "config").read_text(encoding="utf-8"))
        fields_install = {item.get("field") for step in install for item in step["items"]}
        fields_config = {item.get("field") for step in config for item in step["items"]}
        for field in ("hermes_mirror", "hermes_pypi_index"):
            self.assertIn(field, fields_install)
            self.assertIn(field, fields_config)
        self.assertFalse(any(item.get("field") == "hermes_repo_url" for step in install + config for item in step["items"]))

    def test_all_download_sources_map_to_expected_pypi_urls(self):
        callback = (ROOT / "cmd" / "install_callback").read_text(encoding="utf-8")
        for source in ("huawei", "aliyun", "tencent", "custom", "direct"):
            self.assertIn(source, callback)
        self.assertIn("https://repo.huaweicloud.com/repository/pypi/simple/", callback)
        self.assertIn("https://mirrors.aliyun.com/pypi/simple/", callback)
        self.assertIn("https://mirrors.cloud.tencent.com/pypi/simple/", callback)
        self.assertNotIn("hermes_repo_url", callback)


if __name__ == "__main__":
    unittest.main()

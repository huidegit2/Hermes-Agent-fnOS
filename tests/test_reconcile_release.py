"""Exercise scheduled recovery without contacting GitHub or changing Git refs."""

from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts import reconcile_release as release


VERSION = "99.0.0-12"
TAG = "v" + VERSION
COMMIT = "a" * 40
HEAD = "b" * 40
ROOT = Path(__file__).resolve().parent.parent


class TestPushedCommit(unittest.TestCase):
    def test_annotated_tag_is_peeled_and_checked_against_main(self):
        refs = f"{HEAD}\trefs/heads/main\n{'c' * 40}\trefs/tags/{TAG}\n{COMMIT}\trefs/tags/{TAG}^{{}}"
        with (
            mock.patch.object(release, "output", side_effect=[refs, HEAD, f"version = {VERSION}\n"]) as output,
            mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
        ):
            self.assertEqual(release.pushed_commit(VERSION), COMMIT)
        self.assertEqual(output.call_args_list[0].args, ("git", "ls-remote", "origin", "refs/heads/main",
                                                        f"refs/tags/{TAG}", f"refs/tags/{TAG}^{{}}"))
        run.assert_called_once_with(["git", "merge-base", "--is-ancestor", COMMIT, "HEAD"], cwd=ROOT)
        output.assert_called_with("git", "show", f"{COMMIT}:manifest")

    def test_missing_exact_tag_unrelated_commit_or_wrong_manifest_is_ignored(self):
        main = f"{HEAD}\trefs/heads/main\n"
        for tag, code, version in [("v99.0.0", 0, VERSION), (TAG, 1, VERSION), (TAG, 0, "99.0.0")]:
            with (
                self.subTest(tag=tag, code=code, version=version),
                mock.patch.object(release, "output", side_effect=[main + f"{COMMIT}\trefs/tags/{tag}", HEAD,
                                                                  f"version = {version}"]),
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code)),
            ):
                self.assertIsNone(release.pushed_commit(VERSION))

    def test_stale_checkout_does_not_schedule_a_release(self):
        with mock.patch.object(release, "output", side_effect=[f"{COMMIT}\trefs/heads/main", HEAD]):
            with self.assertRaisesRegex(RuntimeError, "main changed"):
                release.pushed_commit(VERSION)


class TestScheduledRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("fnpack.json", "README.md", "ICON_256.PNG"):
            (self.root / name).write_bytes((ROOT / name).read_bytes())
        self.index = self.root / "fnpack.json"
        (self.root / "manifest").write_text(f"version = {VERSION}\n", encoding="utf-8")
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(release, "ROOT", self.root))
        stack.enter_context(mock.patch.object(release.sync_upstream, "ROOT", self.root))
        self.commit = stack.enter_context(mock.patch.object(release, "pushed_commit", return_value=COMMIT))
        self.output = stack.enter_context(mock.patch.object(release, "output"))
        self.download = stack.enter_context(mock.patch.object(subprocess, "run", side_effect=self.fake_download))
        self.files = {name: name.encode() for name in release.REQUIRED if name != release.SUMS}
        self.files[release.SUMS] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in self.files.items()
        ).encode()
        self.published = {
            "tag_name": TAG, "draft": False, "prerelease": False, "published_at": "2026-12-22T09:01:00Z",
            "assets": [
                {"name": name, "state": "uploaded", "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
                for name, data in self.files.items()
            ],
        }

    def fake_download(self, cmd, *, cwd, check):
        self.assertEqual(cmd[:5], ["gh", "release", "download", TAG, "--dir"])
        self.assertTrue(check)
        self.assertEqual(cwd, self.root)
        self.assertEqual(cmd[7::2], [*release.SLIM, release.SUMS])
        for name in cmd[7::2]:
            (Path(cmd[5]) / name).write_bytes(self.files[name])

    def reconcile(self, *releases):
        self.output.side_effect = ["[]", json.dumps([[{"tag_name": "v99.0.0"}], releases])]
        return release.reconcile()

    def test_missing_release_reuses_exact_revision_commit_without_tagging(self):
        self.assertEqual(self.reconcile(), {"action": "rebuild", "version": VERSION, "ref": COMMIT})
        self.commit.assert_called_once_with(VERSION)
        self.download.assert_not_called()

    def test_does_not_guess_a_tag_or_treat_api_errors_as_missing_releases(self):
        self.commit.return_value = None
        self.assertEqual(release.reconcile(), {})
        self.output.assert_not_called()
        self.commit.return_value = COMMIT
        self.output.side_effect = ["[]", subprocess.CalledProcessError(1, "gh api")]
        with self.assertRaises(subprocess.CalledProcessError):
            release.reconcile()
        self.download.assert_not_called()

    def test_active_workflow_defers_upstream_and_recovery(self):
        for status, branch, sha in [("queued", TAG, HEAD), ("in_progress", "main", HEAD), ("waiting", None, COMMIT)]:
            with self.subTest(status=status):
                self.output.side_effect = [json.dumps([{"status": status, "headBranch": branch, "headSha": sha}])]
                self.assertEqual(release.reconcile(), {"action": "defer"})
        self.download.assert_not_called()

    def test_only_verified_published_assets_register_once(self):
        self.assertEqual(self.reconcile(self.published), {"action": "register", "version": VERSION})
        registered = self.index.read_bytes()
        entry = json.loads(registered)["apps"][release.APP]["releases"][VERSION]
        for arch, name in zip(("x86", "arm"), release.SLIM):
            package = entry["packages"][arch]
            self.assertEqual(package["sha256"], hashlib.sha256(self.files[name]).hexdigest())
            self.assertEqual(package["size"], len(self.files[name]))
            self.assertTrue(package["download_url"].endswith(f"/{TAG}/{name}"))
        self.assertEqual(entry["updated_at"], self.published["published_at"])
        self.assertEqual(self.reconcile(self.published), {})
        self.assertEqual(self.reconcile(), {})  # Deleted indexed release requires manual review.
        self.download.assert_called_once()
        self.assertEqual(self.index.read_bytes(), registered)

    def test_no_implicit_replacement_of_incomplete_draft_or_prerelease_assets(self):
        for changes in ({"draft": True}, {"prerelease": True}, {"assets": self.published["assets"][1:]}):
            with self.subTest(changes=changes):
                self.assertEqual(self.reconcile({**self.published, **changes}), {})
        self.download.assert_not_called()

    def test_bad_digest_or_checksum_rejects_registration(self):
        before = self.index.read_bytes()
        self.files[release.SLIM[0]] = self.files[release.SLIM[0]].upper()
        with self.assertRaisesRegex(ValueError, "metadata"):
            self.reconcile(self.published)
        self.published["assets"][0]["digest"] = None
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.reconcile(self.published)
        self.assertEqual(self.index.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

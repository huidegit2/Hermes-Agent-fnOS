"""Regression tests for local startup, renderer publication and Full repair."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

from test_supervisor import load_supervisor


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with mock.patch.dict(os.environ, TRIM_PKGVAR=tmp.name):
            self.sup = load_supervisor()
        self.env = self.sup.build_subprocess_env({}, renderer=False)
        self.bin = self.sup.hermes_bin()
        self.bin.parent.mkdir(parents=True)
        self.bin.write_text('#!/bin/sh\n[ "$1" = --print-runtime-command ] || exit 127\necho "[]"\n')
        self.bin.chmod(0o755)
        self.seed = self.sup.offline_seed
        self.web = self.sup.webapp_dist
        self.addCleanup(self.web.source_hash.cache_clear)
        self.dist = self.sup.PACKAGED_WEBAPP_DIR
        self.checkout = self.sup.INSTALL_DIR / 'apps/desktop/dist-webapp'

    def renderer(self, path, digest='a'):
        (path / 'assets').mkdir(parents=True, exist_ok=True)
        (path / 'index.html').write_text('<html><head></head><body><script src="./assets/main-x.js"></script></body></html>')
        (path / 'assets/main-x.js').write_text(digest * 3)
        (path / 'assets/lazy.js').write_text('export default 42;\n' * 100)
        (path / 'hermes-build.json').write_text(json.dumps({
            'schema': 1, 'product': 'webapp', 'inputs': {'sourceHash': digest},
            'outputHash': self.web.output_hash(path),
        }))

    def archive(self, *, full=False, incomplete=False):
        src = self.root / 'input'
        self.renderer(src)
        if incomplete:
            (src / 'assets/main-x.js').unlink()
        path = self.root / 'dist.tar.gz'
        with tarfile.open(path, 'w:gz') as tf:
            tf.add(src, arcname='./hermes-agent/apps/desktop/dist-webapp' if full else 'dist-webapp')
        return path

    def test_local_probe_rejects_missing_managed_interpreter(self):
        self.assertTrue(self.sup.is_hermes_cli_installed(self.env))
        facts = self.sup.HERMES_HOME / 'installs' / self.seed.install_id(self.root) / 'facts.json'
        facts.parent.mkdir(parents=True)
        facts.write_text(json.dumps({'packages': {'venv': {'environment': '/nonexistent'}}}))
        self.assertFalse(self.sup.is_hermes_cli_installed(self.env))

    def test_probe_timeout_or_indeterminate_error_never_starts_installation(self):
        for outcome in (subprocess.TimeoutExpired('probe', 20), subprocess.CompletedProcess([], 1)):
            with (mock.patch.object(subprocess, 'run', side_effect=[outcome]),
                  mock.patch.object(self.sup.signal, 'signal'), mock.patch.object(self.sup, 'run_portal_task') as start):
                with self.assertRaises(RuntimeError):
                    self.sup.main()
                start.assert_not_called()

    def test_portal_status_does_not_run_probe(self):
        state = self.sup.PortalState('update')
        with mock.patch.object(self.sup, 'is_hermes_installed', return_value=True) as check:
            state.set_error('retry')
            for _ in range(3):
                self.assertTrue(state.snapshot()['can_skip_update'])
            check.assert_called_once()

    def test_missing_renderer_never_runs_full_install(self):
        with (mock.patch.object(self.sup, 'find_full_seed_archive', return_value=self.root / 'seed'),
              mock.patch.object(self.sup, 'run_portal_task', return_value=True) as portal,
              mock.patch.object(self.sup.signal, 'signal'), mock.patch.object(sys, 'argv', ['supervisor', '--prepare'])):
            self.assertEqual(self.sup.main(), 0)
            portal.assert_called_once_with('bootstrap', 9120)
        with mock.patch.object(self.sup, 'run_logged_cmd') as installer:
            self.sup.run_online_bootstrap(self.env, {}, self.sup.PortalState('bootstrap'))
            installer.assert_not_called()

    def test_update_and_build_do_not_inherit_stale_renderer(self):
        self.env['HERMES_WEBAPP_DIST'] = 'old'
        calls = []

        def run(cmd, env, *args, **kwargs):
            self.assertNotIn('HERMES_WEBAPP_DIST', env)
            calls.append(cmd[1])
            if cmd[1] == 'webapp':
                self.renderer(self.checkout)
            return 0

        with mock.patch.object(self.web, 'source_hash', return_value='a'), mock.patch.object(self.sup, 'run_logged_cmd', run):
            self.sup.run_upstream_update(self.env, {}, self.sup.PortalState('update'))
        self.assertEqual(calls, ['update', 'webapp'])
        self.assertEqual(self.env['HERMES_WEBAPP_DIST'], str(self.dist))
        self.assertTrue(self.web.compatible(self.checkout, 'a'))
        self.assertTrue(self.web.compatible(self.dist, 'a', published=True))

    def test_slim_resumes_after_launcher_was_published(self):
        self.bin.unlink()
        runs = []

        def install(*_args, **_kwargs):
            self.assertTrue(self.sup.BOOTSTRAP_PENDING_FILE.is_file())
            runs.append(True)
            self.bin.write_text('#!/bin/sh\nexit 0\n')
            self.bin.chmod(0o755)
            return 0 if len(runs) == 2 else 1

        state = self.sup.PortalState('bootstrap')
        with (mock.patch.object(self.sup.shutil, 'which', return_value='/usr/bin/git'),
              mock.patch.object(self.sup, 'preserve_stale_install'),
              mock.patch.object(self.sup, 'stage_bundled_uv'),
              mock.patch.object(self.sup, 'run_logged_cmd', side_effect=install)):
            with self.assertRaisesRegex(RuntimeError, 'exit 1'):
                self.sup.run_online_bootstrap(self.env, {}, state)
            self.assertTrue(self.sup.is_hermes_cli_installed(self.env))
            self.sup.TRIGGER_UPDATE_FILE.touch()
            with (mock.patch.object(self.sup, 'run_portal_task', return_value=True) as portal,
                  mock.patch.object(self.sup.signal, 'signal'),
                  mock.patch.object(sys, 'argv', ['supervisor', '--prepare'])):
                self.assertEqual(self.sup.main(), 0)
                portal.assert_called_once_with('bootstrap', 9120)
            self.sup.run_online_bootstrap(self.env, {}, state)
            self.sup.run_online_bootstrap(self.env, {}, state)
        self.assertEqual(len(runs), 2)
        self.assertFalse(self.sup.BOOTSTRAP_PENDING_FILE.exists())

    def test_corrupt_renderer_is_repaired_from_verified_archive(self):
        self.sup.WEBAPP_DIST_ARCHIVE = self.archive()
        with (mock.patch.object(self.web, 'source_hash', return_value='a'),
              mock.patch.object(self.sup, 'run_logged_cmd') as run):
            self.assertEqual(self.sup.ensure_renderer(self.env, print), self.dist)
            for name, replacement in [('assets/lazy.js', None), ('assets/main-x.js', b'x'),
                                      ('assets/lazy.js.gz', b'bad gzip')]:
                path = self.dist / name
                self.assertTrue(path.is_file())
                if replacement is None:
                    path.unlink()
                else:
                    path.write_bytes(replacement)
                self.assertFalse(self.web.compatible(self.dist, 'a', published=True))
                self.assertEqual(self.sup.ensure_renderer(self.env, print), self.dist)
                self.assertTrue(self.web.compatible(self.dist, 'a', published=True))
            self.renderer(self.checkout)
            (self.checkout / 'assets/lazy.js').unlink()
            self.assertFalse(self.web.compatible(self.checkout, 'a'))
            self.renderer(self.checkout)
            (self.checkout / 'assets/lazy.js').write_bytes(b'export')
            self.assertFalse(self.web.compatible(self.checkout, 'a'))
            run.assert_not_called()

    def test_mismatch_prefers_matching_checkout_and_rejects_stale_or_incomplete_assets(self):
        self.renderer(self.dist, 'b')
        self.renderer(self.checkout)
        with mock.patch.object(self.web, 'source_hash', return_value='a'):
            self.assertEqual(self.sup.resolve_active_webapp_dist(), self.checkout)
            (self.checkout / '.hermes-stale').touch()
            self.assertIsNone(self.sup.resolve_active_webapp_dist())
        for incomplete, digest in [(False, 'b'), (True, 'a')]:
            file = self.archive(incomplete=incomplete)
            self.assertFalse(self.web.stage_renderer(file, self.dist, digest, print))
            self.assertEqual((self.dist / 'assets/main-x.js').read_text(), 'bbb')

    def test_preloads_cannot_replace_entry_and_empty_assets_fall_back_to_checkout(self):
        self.assertTrue(self.web.stage_renderer(self.archive(), self.dist, 'a', print))
        self.renderer(self.checkout)
        entry = self.dist / 'index.html'
        preload = '<link rel="modulepreload" href="./assets/main-x.js">'
        entry.write_text('<html><head>' + preload + '</head><!-- <script src="./assets/main-x.js"></script> --></html>')
        with mock.patch.object(self.web, 'source_hash', return_value='a'):
            self.assertEqual(self.sup.resolve_active_webapp_dist(), self.checkout)
            self.assertTrue(self.web.stage_renderer(self.archive(), self.dist, 'a', print))
            (self.dist / 'assets/main-x.js').write_bytes(b'')
            self.assertEqual(self.sup.resolve_active_webapp_dist(), self.checkout)
            self.assertTrue(self.web.stage_renderer(self.archive(), self.dist, 'a', print))
            entry.write_text(entry.read_text().replace('<head>', '<head><link href="./assets/theme.css">'))
            (self.dist / 'assets/theme.css').touch()
            self.assertEqual(self.sup.resolve_active_webapp_dist(), self.checkout)

    def test_basic_configuration_is_repeatable_and_preserves_custom_changes(self):
        path = self.sup.HERMES_HOME / 'config.yaml'
        path.write_text('model: test\n')
        basic = self.sup.webapp_config.initialize_basic
        basic(path, 9120)
        first = path.read_bytes()
        basic(path, 9120)
        self.assertEqual(path.read_bytes(), first)
        basic(path, 9121)
        self.assertEqual(path.read_bytes(), first.replace(b'9120', b'9121'))
        custom = first.replace(b'  port:', b'  isolate_listener: true\n  port:')
        path.write_bytes(custom)
        with self.assertRaises(RuntimeError):
            basic(path, 9121)
        self.assertEqual(path.read_bytes(), custom)

    def test_full_frontend_only_and_broken_slim_rollback(self):
        self.assertTrue(self.web.stage_renderer(self.archive(full=True), self.dist, 'a', print, full=True))
        broken = self.root / 'damaged.gz'
        broken.write_bytes(b'not an archive')
        with self.assertRaises(tarfile.TarError):
            self.web.stage_renderer(broken, self.dist, 'b', print)
        rename = Path.rename

        def fail_new(path, target):
            if path.name == 'new':
                raise OSError('disk full')
            return rename(path, target)

        with mock.patch.object(Path, 'rename', fail_new), self.assertRaises(OSError):
            self.web.stage_renderer(self.archive(), self.dist, 'a', print)
        self.assertTrue(self.web.compatible(self.dist, 'a', published=True))
        self.assertFalse(any(self.dist.parent.parent.glob('.webapp-*.previous')))

    def test_unreadable_packaged_frontend_falls_back_to_build(self):
        self.sup.WEBAPP_DIST_ARCHIVE = self.root / 'damaged.gz'
        self.sup.WEBAPP_DIST_ARCHIVE.write_bytes(b'not an archive')

        def build(cmd, *_args, **_kwargs):
            self.assertEqual(cmd[1:], ['webapp', '--build-only'])
            self.renderer(self.checkout)
            return 0

        with (mock.patch.object(self.web, 'source_hash', return_value='a'),
              mock.patch.object(self.sup, 'run_logged_cmd', side_effect=build) as run):
            self.assertEqual(self.sup.ensure_renderer(self.env, print), self.dist)
            run.assert_called_once()
        self.assertTrue(self.web.compatible(self.dist, 'a', published=True))

    def test_full_rollback_and_preservation_of_user_files(self):
        home = self.sup.HERMES_HOME
        stage = self.root / 'stage'
        ident = self.seed.install_id(self.root)
        for name in ['hermes-agent/entry', '.seed-meta.json', 'home/tools/facts.json', 'userhome/.local/bin/hermes',
                     f'home/installs/{ident}/facts.json', 'home/skills/custom', 'home/SOUL.md', 'home/plugins/test']:
            for base, value in [(stage, 'seed'), (self.root, 'existing')]:
                item = base / name
                item.parent.mkdir(parents=True, exist_ok=True)
                item.write_text(value)
        with self.assertRaisesRegex(RuntimeError, 'probe failed'):
            self.seed._promote(stage, self.root, mock.Mock(side_effect=RuntimeError('probe failed')), print)
        self.assertEqual((home / 'tools/facts.json').read_text(), 'existing')
        self.assertTrue(self.bin.exists())
        self.seed._promote(stage, self.root, lambda: None, print)
        self.assertEqual((home / 'tools/facts.json').read_text(), 'seed')
        for name in ['SOUL.md', 'skills/custom', 'plugins/test']:
            self.assertEqual((home / name).read_text(), 'existing')
        self.assertTrue(any(self.root.glob('hermes-runtime.backup-*/hermes-agent/.hermes/bin/hermes')))

    def test_full_recovery_after_process_exits_during_promotion_and_rollback(self):
        stage = self.root / '.seed-stage-test'
        for name in ['hermes-agent/entry', '.seed-meta.json', 'home/tools/facts.json',
                     'userhome/.local/bin/hermes', f'home/installs/{self.seed.install_id(self.root)}/facts.json']:
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('new')
        original_tool = self.root / 'home/tools/facts.json'
        original_tool.write_text('old tool')
        server = str(Path(self.seed.__file__).parent)

        def child(script):
            return subprocess.run([sys.executable, '-c', script], cwd=self.root,
                                  env=dict(os.environ, PYTHONPATH=server)).returncode

        prefix = 'import os, offline_seed as s\nfrom pathlib import Path\nvar = Path.cwd()\n'
        self.assertEqual(child(prefix + "s._promote(var / '.seed-stage-test', var, lambda: os._exit(23), print)"), 23)
        self.assertFalse(self.bin.exists())
        self.assertTrue((self.root / 'userhome/.local/bin/hermes').exists())
        self.assertEqual(child(prefix + '''
rename = Path.rename
def interrupted(self, to):
    result = rename(self, to)
    if self == var / 'home/tools/facts.json':
        os._exit(24)
    return result
Path.rename = interrupted
s.recover(var, print)
'''), 24)
        self.assertFalse(original_tool.exists())
        self.seed.recover(self.root, print)
        self.seed.recover(self.root, print)
        self.assertEqual(original_tool.read_text(), 'old tool')
        self.assertTrue(self.bin.exists())
        self.assertFalse((self.root / 'userhome/.local/bin/hermes').exists())
        self.assertFalse(stage.exists())
        self.assertFalse((self.root / self.seed._JOURNAL).exists())

    def test_node_probe_uses_bundled_library_directory(self):
        (self.sup.INSTALL_DIR / 'scripts/build').mkdir(parents=True)
        (self.sup.INSTALL_DIR / 'scripts/build/freshness.mjs').touch()
        (self.sup.RUNTIME_DIR / 'facts.json').write_text(json.dumps({'packages': {'node': {'entry': 'node-test'}}}))
        lib = self.root / 'runtime/lib'
        lib.mkdir(parents=True)
        result = subprocess.CompletedProcess([], 0, stdout='a' * 64 + '\n')
        with mock.patch.object(subprocess, 'run', return_value=result) as run:
            self.assertEqual(self.web.source_hash(self.sup.INSTALL_DIR, self.sup.RUNTIME_DIR, lib), 'a' * 64)
        self.assertEqual(run.call_args.kwargs['env']['LD_LIBRARY_PATH'].split(':')[0], str(lib))

    def test_config_failure_does_not_delete_user_settings(self):
        cfg = self.sup.HERMES_HOME / 'config.yaml'
        raw = 'webapp:\n  public_url: https://example.org\n  isolate_listener: true\n  custom: abc\n'
        cfg.write_text(raw)
        for python in (None, Path('/managed/python')):
            with (mock.patch.object(self.sup, 'find_venv_python', return_value=python),
                  mock.patch.object(self.sup, 'run_logged_cmd', return_value=1), self.assertRaises(RuntimeError)):
                self.sup.patch_webapp_config({}, {'HERMES_PORT': '9456'}, print)
            self.assertEqual(cfg.read_text(), raw)
            self.assertFalse(self.sup.DEFAULTS_APPLIED_FILE.exists())

    def test_workspace_conflict_warns_without_overwriting(self):
        messages = []
        link = self.sup.HERMES_HOME / 'workspace'
        share = self.root / 'share'
        with mock.patch.dict(os.environ, TRIM_DATA_SHARE_PATHS=str(share)):
            link.mkdir()
            (link / 'work').touch()
            self.sup.ensure_workspace_link(messages.append)
            self.assertIn('未挂载', messages[-1])
            self.assertTrue((link / 'work').is_file())
            link.rename(self.root / 'saved')
            link.symlink_to(self.root / 'missing')
            self.sup.ensure_workspace_link(messages.append)
            self.assertTrue(link.samefile(share))

    def test_update_lock_wait_can_be_interrupted(self):
        with (self.sup.INSTALL_DIR / '.hermes-update.lock').open('wb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            worker = threading.Thread(target=self.sup.wait_for_update_lock_clear, daemon=True)
            worker.start()
            worker.join(timeout=0.15)
            self.assertTrue(worker.is_alive())
            self.sup._SHUTDOWN.set()
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())

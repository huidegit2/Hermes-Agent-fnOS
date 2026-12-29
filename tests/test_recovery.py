"""Exercise fnOS recovery choices without a live NAS, network or Hermes account."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

from test_supervisor import load_supervisor, ROOT


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.app = self.root / 'app'
        self.var = self.root / 'var'
        (self.app / 'ui').mkdir(parents=True)
        shutil.copyfile(ROOT / 'app/ui/config', self.app / 'ui/config')
        (self.app / 'seed').mkdir()
        self.paths = dict(TRIM_PKGVAR=str(self.var), HERMES_APP_DIR=str(self.app), TRIM_APPDEST=str(self.app))
        with patch.dict(os.environ, self.paths):
            self.s = load_supervisor()
        self.env = self.s.build_subprocess_env({}, renderer=False)
        self.seed = self.s.offline_seed
        self.web = self.s.webapp_dist
        self.addCleanup(self.web.source_hash.cache_clear)
        self.archive = self.s.SEED_ARCHIVE_GZ
        self.launcher = self.s.hermes_bin()
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text('#!/bin/sh\n[ "$1" = --print-runtime-command ] || exit 127\n')
        self.launcher.chmod(0o755)

    def mode(self):
        with (patch.object(self.s.signal, 'signal'), patch.object(sys, 'argv', ['supervisor', '--prepare']),
              patch.object(self.s, 'run_portal_task', return_value=True) as portal,
              patch.object(self.s, 'finalize_configuration'), patch.object(self.s, 'write_gateway_runtime_env')):
            self.assertEqual(self.s.main(), 0)
        return portal.call_args.args[0] if portal.called else None

    def node_layout(self):
        script = self.s.INSTALL_DIR / 'scripts/build/freshness.mjs'
        script.parent.mkdir(parents=True)
        script.touch()
        (self.s.RUNTIME_DIR / 'facts.json').write_text(json.dumps({'packages': {'node': {'entry': 'node-test'}}}))
        return self.s.RUNTIME_DIR / 'node-test/bin/node'

    def node_archive(self, entry='node-test'):
        binary = self.root / 'fake-node'
        binary.write_text('#!/bin/sh\necho ' + 'a' * 64 + '\n')
        binary.chmod(0o755)
        with tarfile.open(self.archive, 'w:gz') as archive:
            archive.add(binary, arcname='home/tools/' + entry + '/bin/node')
            archive.add(binary, arcname='hermes-agent/unrelated')

    def test_full_takes_over_interrupted_slim_even_with_launcher(self):
        s = self.s
        self.archive.touch()
        s.BOOTSTRAP_PENDING_FILE.touch()
        self.assertEqual(self.mode(), 'seed')
        self.launcher.unlink()
        self.assertEqual(self.mode(), 'seed')
        state = s.PortalState('seed')
        with (patch.object(self.seed, 'deploy', side_effect=[RuntimeError('incomplete'), None]) as deploy,
              patch.object(s, 'run_logged_cmd') as online):
            with self.assertRaisesRegex(RuntimeError, 'incomplete'):
                s.run_offline_repair(self.env, {}, state)
            self.assertTrue(s.BOOTSTRAP_PENDING_FILE.exists())
            s.run_offline_repair(self.env, {}, state)
            self.assertFalse(s.BOOTSTRAP_PENDING_FILE.exists())
            self.assertEqual(deploy.call_count, 2)
            online.assert_not_called()

    def test_missing_node_full_restores_only_matching_package(self):
        node = self.node_layout()
        self.node_archive()
        self.assertEqual(self.mode(), 'seed')
        marker = self.s.INSTALL_DIR / 'keep'
        marker.write_text('newer checkout')
        self.s.run_offline_repair(self.env, {}, self.s.PortalState('seed'))
        self.assertTrue(node.is_file())
        self.assertEqual(self.s.renderer_source_hash(), 'a' * 64)
        self.assertEqual(marker.read_text(), 'newer checkout')
        self.assertFalse((marker.parent / 'unrelated').exists())
        self.assertIsNone(self.s.runtime_repair(self.env))
        self.assertEqual(self.mode(), 'bootstrap')  # Renderer only.

    def test_node_mismatch_and_failed_validation_preserve_original(self):
        node = self.node_layout()
        node.parent.mkdir(parents=True)
        keep = node.parent / 'keep'
        keep.touch()
        self.node_archive('node-other')
        with self.assertRaisesRegex(RuntimeError, '匹配'):
            self.s.run_offline_repair(self.env, {}, self.s.PortalState('seed'))
        self.node_archive()
        with self.assertRaisesRegex(RuntimeError, 'probe failed'):
            self.seed.repair_node(self.archive, self.var, 'node-test', Mock(side_effect=RuntimeError('probe failed')), print)
        self.assertTrue(keep.exists())
        self.assertFalse(node.exists())
        self.assertFalse((self.var / self.seed._JOURNAL).exists())
        self.assertFalse((self.var / self.seed._STAGING).exists())

    def test_missing_node_slim_starts_installer(self):
        self.node_layout()
        self.assertEqual(self.mode(), 'bootstrap')
        with (patch.object(self.s, 'run_logged_cmd', return_value=0) as run,
              patch.object(self.s, 'preserve_stale_install'), patch.object(shutil, 'which', return_value='tool')):
            self.s.run_online_bootstrap(self.env, {}, self.s.PortalState('bootstrap'))
        self.assertEqual(run.call_args.args[0][0:2], ['bash', str(self.s.INSTALL_SCRIPT)])

    def test_node_timeout_preserves_install_and_exposes_retry(self):
        node = self.node_layout()
        node.parent.mkdir(parents=True)
        node.touch(mode=0o755)
        self.archive.touch()
        with (patch.object(self.s, 'is_hermes_cli_installed', return_value=True),
              patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('node', 30)),
              patch.object(self.s, 'run_logged_cmd') as run, patch.object(self.seed, 'deploy') as deploy):
            self.assertEqual(self.mode(), 'bootstrap')
            with self.assertRaises(self.web.NodeProbeError):
                self.s.run_portal_attempt(self.s.PortalState('bootstrap'))
            run.assert_not_called()
            deploy.assert_not_called()

    def test_interrupted_extraction_reclaims_only_owned_stage(self):
        other = self.var / '.seed-stage-unrelated'
        other.mkdir()
        script = '''
from pathlib import Path
import offline_seed as seed, os
with seed._staging(Path.cwd(), print) as stage:
    (stage / 'partial').write_bytes(b'partial data')
    os._exit(23)
'''
        result = subprocess.run([sys.executable, '-c', script], cwd=self.var,
                                env=dict(os.environ, PYTHONPATH=str(self.s.SERVER_DIR)), timeout=10)
        self.assertEqual(result.returncode, 23)
        self.assertEqual(len(list(self.var.glob('.seed-stage-*/partial'))), 1)
        self.seed.recover(self.var, print)
        self.seed.recover(self.var, print)
        self.assertEqual(list(self.var.glob('.seed-stage-*')), [other])
        self.assertFalse((self.var / self.seed._STAGING).exists())

    def test_recovery_waits_for_active_extractor(self):
        stage = self.var / '.seed-stage-owned'
        stage.mkdir()
        (self.var / self.seed._STAGING).write_text(json.dumps({'stage': stage.name, 'inode': stage.stat().st_ino}))
        with self.seed.stage_lock(stage):
            worker = threading.Thread(target=self.seed.recover, args=(self.var, print), daemon=True)
            worker.start()
            worker.join(timeout=0.15)
            self.assertTrue(worker.is_alive())
            self.assertTrue(stage.is_dir())
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertFalse(stage.exists())

    def test_replaced_stage_is_not_removed(self):
        stage = self.var / '.seed-stage-owned'
        stage.mkdir()
        (self.var / self.seed._STAGING).write_text(json.dumps({'stage': stage.name, 'inode': stage.stat().st_ino}))
        stage.rename(self.var / 'moved')
        stage.mkdir()
        with self.assertRaisesRegex(RuntimeError, '已更换'):
            self.seed.recover(self.var, print)
        self.assertTrue(stage.is_dir())

    def test_renderer_retry_does_not_repeat_successful_update(self):
        s = self.s
        s.TRIGGER_UPDATE_FILE.touch()
        state = s.PortalState('update')
        with (patch.object(s, 'run_logged_cmd', return_value=0) as run,
              patch.object(s, 'ensure_renderer', side_effect=[RuntimeError('renderer failure'), None]) as renderer,
              patch.object(s, 'ensure_workspace_link'), patch.object(s, 'patch_webapp_config'),
              patch.object(s, 'has_configured_auth', return_value=True)):
            with self.assertRaisesRegex(RuntimeError, 'renderer failure'):
                s.run_portal_attempt(state)
            self.assertFalse(s.TRIGGER_UPDATE_FILE.exists())
            self.assertEqual(self.mode(), 'bootstrap')  # Same result after restart.
            s.run_portal_attempt(state)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(renderer.call_count, 2)
            self.assertTrue(state.ready_to_handoff.is_set())

    def test_failed_update_is_still_retryable(self):
        s = self.s
        s.TRIGGER_UPDATE_FILE.touch()
        with patch.object(s, 'run_logged_cmd', return_value=1):
            with self.assertRaisesRegex(RuntimeError, 'hermes update'):
                s.run_portal_attempt(s.PortalState('update'))
        self.assertTrue(s.TRIGGER_UPDATE_FILE.is_file())
        self.assertEqual(self.mode(), 'update')

    def test_uv_aliases_new_and_existing_installs(self):
        old = self.root / 'build-host'
        rel = Path('home/tools/uv-python')
        for fresh in (True, False):
            root = self.root / ('stage' if fresh else 'existing')
            uv = root / rel
            target = uv / 'cpython-3.14.9-linux-x86_64-gnu'
            target.mkdir(parents=True)
            link = uv / 'cpython-3.14-linux-x86_64-gnu'
            link.symlink_to(old / rel / target.name)
            keep = uv / 'cpython-custom'
            keep.symlink_to(self.root / 'custom')
            if fresh:
                self.seed.relocate_seed_paths(str(old), str(self.var), print, stage=root)
            else:
                (root / '.seed-meta.json').write_text(json.dumps({'build_var_dir': str(old)}))
                self.seed.recover(root, print)
            self.assertEqual(os.readlink(link), target.name)
            self.assertTrue(link.samefile(target))
            self.assertEqual(os.readlink(keep), str(self.root / 'custom'))

    def config(self, user='', password=''):
        env = dict(self.paths, hermes_port='9120', hermes_username=user, hermes_password=password)
        subprocess.run(['bash', str(ROOT / 'cmd/config_callback')], env=env, check=True, timeout=10)

    def test_rename_round_trip_through_managed_python_preserves_settings(self):
        s = self.s
        s.CONFIG_ENV.write_text('HERMES_USERNAME=before\n')
        self.config("O'Neil 管理员")
        self.config()  # An unrelated save must preserve the pending request.
        pending = self.var / '.pending_username'
        self.assertEqual(s.current_settings()['HERMES_USERNAME'], "O'Neil 管理员")
        self.assertTrue(pending.exists())
        self.assertFalse(s.PENDING_PASS_FILE.exists())
        # Use the production subprocess and config writer, with only the upstream API stubbed.
        pkg = s.INSTALL_DIR / 'hermes_cli'
        pkg.mkdir()
        (pkg / '__init__.py').touch()
        (pkg / 'config.py').write_text('''
from pathlib import Path
import json, os
path = Path(os.environ['HERMES_HOME']) / 'config.yaml'
def read_raw_config(): return json.loads(path.read_text())
load_config = read_raw_config
def save_config(cfg, **kwargs): path.write_text(json.dumps(cfg))
''')
        path = s.HERMES_HOME / 'config.yaml'
        path.write_text('{}')
        account = {'username': 'before', 'password_hash': 'unchanged', 'custom': 17}
        with patch.object(s, 'find_venv_python', return_value=Path(sys.executable)):
            with self.assertRaises(RuntimeError):
                s.patch_webapp_config(self.env, s.current_settings(), lambda _: None)
            self.assertTrue(pending.exists())
            path.write_text(json.dumps({'dashboard': {'basic_auth': account}, 'custom': 'keep'}))
            s.patch_webapp_config(self.env, s.current_settings(), print)
            saved = json.loads(path.read_text())
            self.assertEqual(saved['dashboard']['basic_auth'], dict(account, username="O'Neil 管理员"))
            self.assertEqual(saved['custom'], 'keep')
            self.assertFalse(pending.exists())
            saved['dashboard']['basic_auth']['username'] = 'manual'
            path.write_text(json.dumps(saved))
            s.patch_webapp_config(self.env, s.current_settings(), print)
            self.assertEqual(json.loads(path.read_text())['dashboard']['basic_auth']['username'], 'manual')

    def test_password_change_supersedes_pending_rename(self):
        self.config('later')
        self.config(password='sample-only')
        self.assertFalse((self.var / '.pending_username').exists())
        self.assertEqual(self.s.current_settings()['HERMES_USERNAME'], 'later')
        self.assertTrue(self.s.PENDING_PASS_FILE.is_file())

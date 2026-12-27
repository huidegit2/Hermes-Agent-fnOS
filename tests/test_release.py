"""Exercise Full archive validation and release refs without a network or GitHub token."""
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from scripts.validate_seed import validate


ROOT = Path(__file__).resolve().parents[1]
VERSION = '99.0.0-1'
TAG = 'v' + VERSION


class SeedValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.meta = dict(schema=1, arch='x86_64', version=VERSION, build_var_dir='/build',
                         build_install_id='0123456789abcdef')
        self.files = {
            'home/installs/0123456789abcdef/facts.json': b'{}',
            'home/tools/facts.json': b'{}',
            'userhome/.local/bin/hermes': b'launcher',
            'hermes-agent/.hermes/bin/hermes': b'launcher',
            'hermes-agent/apps/desktop/dist-webapp/index.html': b'index',
            'hermes-agent/apps/desktop/dist-webapp/hermes-build.json': b'{}',
        }

    def archive(self, compression='gz', *, metadata=True):
        path = self.root / ('seed.tar.' + compression)
        entries = self.files.copy()
        if metadata:
            entries['.seed-meta.json'] = json.dumps(self.meta).encode()
        with tarfile.open(path, 'w:' + compression) as archive:
            for name, data in entries.items():
                info = tarfile.TarInfo('./' + name)
                info.size = len(data)
                info.mode = 0o755 if name.endswith('/hermes') else 0o644
                archive.addfile(info, io.BytesIO(data))
        return path

    def test_matching_target_and_architecture_aliases(self):
        validate(self.archive('xz'), VERSION, 'amd64')
        self.meta['arch'] = 'aarch64'
        validate(self.archive(), VERSION, 'arm64')

    def test_wrong_target_version_or_metadata(self):
        with self.assertRaisesRegex(ValueError, 'architecture'):
            validate(self.archive(), VERSION, 'arm64')
        with self.assertRaisesRegex(ValueError, 'version'):
            validate(self.archive(), '99.0.0', 'x86_64')
        with self.assertRaisesRegex(ValueError, 'Missing .seed-meta'):
            validate(self.archive(metadata=False), VERSION, 'x86_64')
        self.meta['build_install_id'] = 'invalid'
        with self.assertRaisesRegex(ValueError, 'relocation'):
            validate(self.archive(), VERSION, 'x86_64')

    def test_incomplete_runtime(self):
        for name in list(self.files):
            data = self.files.pop(name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Missing'):
                validate(self.archive(), VERSION, 'x86_64')
            self.files[name] = data

    def test_missing_explicit_arm_seed_stops_before_fetching_tools(self):
        env = dict(os.environ, HERMES_BUILD_CACHE=str(self.root), HERMES_SEED_TAR=str(self.root / 'missing.xz'))
        result = subprocess.run(['bash', 'build.sh', 'full', 'arm'], cwd=ROOT, env=env,
                                capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'HERMES_SEED_TAR', result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])


class ReleaseTagTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.org')
        self.git('init', '--bare', 'origin.git')
        self.git('remote', 'add', 'origin', str(self.repo / 'origin.git'))
        self.git('commit', '--allow-empty', '-m', 'build')
        self.build = self.git('rev-parse', 'HEAD')
        self.git('commit', '--allow-empty', '-m', 'main advanced')
        self.git('push', 'origin', 'main')
        self.git('checkout', '--detach', self.build)

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env, text=True,
                              capture_output=True, check=True).stdout.strip()

    def verify(self, *args, success=True):
        result = subprocess.run(['bash', str(ROOT / 'scripts/verify_release_tag.sh'), TAG, self.build, *args],
                                cwd=self.repo, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def test_only_explicit_creation_tags_the_build_after_main_advances(self):
        self.verify(success=False)
        self.assertEqual(self.git('ls-remote', '--tags', 'origin'), '')
        self.verify('--allow-create')
        self.assertEqual(self.git('ls-remote', '--tags', 'origin'), f'{self.build}\trefs/tags/{TAG}')
        self.verify()

    def test_existing_wrong_tag_is_never_moved(self):
        self.git('push', 'origin', 'main:refs/tags/' + TAG)
        self.verify(success=False)
        self.verify('--allow-create', success=False)
        self.assertEqual(self.git('ls-remote', '--tags', 'origin').split()[0], self.git('rev-parse', 'main'))

    def test_annotated_tag_and_unexpected_publish_checkout(self):
        self.git('tag', '-a', TAG, '-m', 'release')
        self.git('push', 'origin', TAG)
        self.verify()
        self.git('checkout', 'main')
        self.verify(success=False)

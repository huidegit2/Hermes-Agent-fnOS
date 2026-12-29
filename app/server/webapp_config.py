"""Run the normal write through the checkout's own configuration API."""
from __future__ import annotations

from pathlib import Path
import re
import sys


def configure(port: int, first_boot: bool, rename: str = '') -> None:
    sys.path.insert(0, str(Path.cwd()))
    from hermes_cli import config

    read = getattr(config, 'require_readable_config_before_write', config.read_raw_config)
    raw = read()
    if not isinstance(raw, dict):
        raise ValueError('config.yaml 顶层必须为映射')
    cfg = config.load_config()
    preserve = set()

    def put(section, name, value, *, override=False):
        original = raw.get(section) or {}
        if not isinstance(original, dict):
            raise ValueError(f'config.yaml 中的 {section} 必须为映射')
        if override or name not in original:
            cfg.setdefault(section, {})[name] = value
            preserve.add((section, name))

    for key, value in {'enabled': True, 'host': '0.0.0.0', 'port': port}.items():
        put('webapp', key, value, override=True)
    put('display', 'language', 'zh')
    if first_boot:
        put('plugins', 'disabled', ['google', 'hermes-mobile-app-connector', 'qqbot', 'weixin'])
        put('curator', 'enabled', False)
    if rename:
        auth = raw.get('dashboard', {}).get('basic_auth')
        if not isinstance(auth, dict) or not auth.get('password_hash'):
            raise ValueError('未找到现有工作台密码，请在配置向导中同时设置账号和密码。')
        cfg.setdefault('dashboard', {})['basic_auth'] = {**auth, 'username': rename}
        preserve.add(('dashboard', 'basic_auth', 'username'))
    config.save_config(cfg, preserve_keys=preserve)
    saved = read()
    if rename:
        account = saved.get('dashboard', {}).get('basic_auth', {})
        if account.get('username') != rename or account.get('password_hash') != auth['password_hash']:
            raise RuntimeError('管理员账号修改未通过回读校验')
    actual = saved.get('webapp', {})
    if actual.get('port') != port or actual.get('enabled') is not True or actual.get('host') != '0.0.0.0':
        raise RuntimeError('Webapp 配置未成功写入')


def initialize_basic(path: Path, port: int) -> None:
    """Without the managed YAML reader, append only to a simple flat mapping."""
    from deployment import atomic_text
    text = path.read_text(encoding='utf-8') if path.exists() else ''
    # Recognise the exact block we generated. Any custom fields still require the YAML reader.
    template = '\nwebapp:\n  enabled: true\n  host: 0.0.0.0\n  port: {}\n\ndisplay:\n  language: zh\n'
    suffix = re.escape(template).replace(re.escape('{}'), r'[0-9]+')
    prefix = re.sub(suffix + r'\Z', '', text)
    for line in prefix.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if not re.fullmatch(r'(?!webapp\s*:|display\s*:)[\w-]+:\s+[\w./-]+\s*', line):
            raise RuntimeError('缺少托管 Python，无法合并已有 config.yaml。已保留原文件，请修复运行环境。')
    updated = prefix + template.format(port)
    if updated != text:
        atomic_text(path, updated)


if __name__ == '__main__':
    configure(int(sys.argv[1]), sys.argv[2] == '1', sys.argv[3] if len(sys.argv) > 3 else '')

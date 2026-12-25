"""Deployment and local compatibility checks for the fnOS Webapp renderer."""
from __future__ import annotations

from functools import lru_cache
import gzip
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

from deployment import atomic_text, extract_tar


_I18N_GUARD_MARKER = 'id="hermes-fnos-i18n-guard"'
_I18N_GUARD_SCRIPT = """<script id="hermes-fnos-i18n-guard">(function(){try{var K="hermes.fnos.display.language";function defLang(){var n=(navigator.language||"").toLowerCase();if(n.indexOf("zh-tw")===0||n.indexOf("zh-hk")===0||n.indexOf("zh-mo")===0||n.indexOf("zh-hant")===0)return"zh-hant";if(n.indexOf("zh")===0)return"zh";return"zh"}function readLocal(){try{var v=localStorage.getItem(K);return v&&v.trim()?v.trim():""}catch(e){return""}}function writeLocal(v){try{if(typeof v==="string"&&v.trim())localStorage.setItem(K,v.trim())}catch(e){}}var origFetch=window.fetch;if(typeof origFetch!=="function")return;window.fetch=function(input,init){var url="";try{url=typeof input==="string"?input:(input&&typeof input.url==="string"?input.url:String(input||""))}catch(e){}var method=((init&&init.method)||(input&&input.method)||"GET").toUpperCase();var isCfg=url.indexOf("/api/config")!==-1&&(url.indexOf("/api/config/")===-1);if(isCfg&&method==="PUT"&&init&&typeof init.body==="string"){try{var body=JSON.parse(init.body);var lang=body&&body.config&&body.config.display&&body.config.display.language;if(typeof lang==="string"&&lang.trim())writeLocal(lang)}catch(e){}}var p=origFetch.apply(this,arguments);if(isCfg&&method==="GET"&&url.indexOf("include_defaults=false")!==-1){return p.then(function(resp){if(!resp||!resp.ok)return resp;return resp.clone().json().then(function(data){if(!data||typeof data!=="object")return resp;var cur=data.display&&typeof data.display==="object"?data.display.language:"";if(typeof cur==="string"&&cur.trim()){writeLocal(cur);return resp}var chosen=readLocal()||defLang();var nextDisplay=Object.assign({},data.display&&typeof data.display==="object"?data.display:{},{language:chosen});var nextData=Object.assign({},data,{display:nextDisplay});var hdrs=new Headers(resp.headers);hdrs.delete("content-length");hdrs.set("content-type","application/json; charset=utf-8");return new Response(JSON.stringify(nextData),{status:resp.status,statusText:resp.statusText,headers:hdrs})}).catch(function(){return resp})})}return p}}catch(e){}})();</script>"""


# The Webapp bridge reports its backend location as a remote-display reason.
# Filter only that stub value, not real desktop GPU warnings or other toasts.
_BROWSER_DISPLAY_MARKER = 'id="hermes-fnos-browser-display"'
_BROWSER_DISPLAY_SCRIPT = """<script id="hermes-fnos-browser-display">
(() => {
  const root = document.documentElement;
  function install() {
    if (root.dataset.hermesDesktopHost !== 'browser') return false;
    const bridge = window.hermesDesktop;
    const reason = bridge && bridge.getRemoteDisplayReason;
    if (typeof reason === 'function' && !Object.isFrozen(bridge)) {
      bridge.getRemoteDisplayReason = async function (...args) {
        const value = await reason.apply(this, args);
        return value === 'Browser-hosted Desktop uses this server as its backend' ? null : value;
      };
    }
    return true;
  }
  // The bridge sets the host attribute immediately after assigning hermesDesktop,
  // before React mounts. Leave the immutable, hashed JS chunks untouched.
  if (install()) return;
  const observer = new MutationObserver(() => { if (install()) observer.disconnect(); });
  observer.observe(root, {attributes: true, attributeFilter: ['data-hermes-desktop-host']});
})();
</script>"""

_MODULEPRELOAD_MARKER = 'data-hermes-fnos-preload="1"'
_MODULEPRELOAD_PREFIXES: tuple[str, ...] = (
    "main-",
    "browser-transport-",
    "vendor-react-",
    "sdk-",
)
_PREFETCH_PREFIXES: tuple[str, ...] = (
    "settings-general-",
)


def _select_modulepreload_assets(dist_dir: Path, html_text: str) -> tuple[list[str], list[str]]:
    """Select core boot JS chunks for <link rel="modulepreload"> and Settings chunk for
    low-priority idle <link rel="prefetch"> under dist-webapp/assets.

    Breaks the serial waterfall where entry.js waits for GET /api/ui-preferences before
    dynamically importing main-*.js and browser-transport-*.js (~7 MB combined), while
    warming Settings JS in the background at idle priority without contending with first paint.
    """
    assets_dir = dist_dir / "assets"
    if not assets_dir.is_dir():
        return [], []
    preload_buckets: dict[str, list[str]] = {p: [] for p in _MODULEPRELOAD_PREFIXES}
    prefetch_buckets: dict[str, list[str]] = {p: [] for p in _PREFETCH_PREFIXES}
    try:
        for entry in sorted(assets_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or entry.is_symlink():
                continue
            name = entry.name
            if not name.endswith(".js"):
                continue
            matched = False
            for prefix in _MODULEPRELOAD_PREFIXES:
                if name.startswith(prefix):
                    preload_buckets[prefix].append(name)
                    matched = True
                    break
            if not matched:
                for prefix in _PREFETCH_PREFIXES:
                    if name.startswith(prefix):
                        prefetch_buckets[prefix].append(name)
                        break
    except OSError:
        return [], []
    preloads: list[str] = []
    for prefix in _MODULEPRELOAD_PREFIXES:
        for name in preload_buckets[prefix]:
            if name in html_text:
                continue
            preloads.append(name)
            if len(preloads) >= 6:
                break
        if len(preloads) >= 6:
            break
    prefetches: list[str] = []
    for prefix in _PREFETCH_PREFIXES:
        for name in prefetch_buckets[prefix]:
            if name in html_text or name in preloads:
                continue
            prefetches.append(name)
            if len(prefetches) >= 3:
                break
    return preloads, prefetches


def patch_webapp_notranslate(dist_dir: Path) -> bool:
    """Patch Webapp index.html for fnOS:
    1) Prevent browser auto-translate extensions from mutating React 19 text nodes (insertBefore crash).
    2) Inject lightweight i18n guard so Webapp defaults to Simplified Chinese and persists language
       switches across browser refreshes even when behind reverse proxies or cold-start races.
    3) Inject <link rel="modulepreload"> for core JS chunks (main, browser-transport, vendor-react, sdk)
       so the browser downloads them in parallel with entry.js and /api/ui-preferences.
    """
    index_html = dist_dir / "index.html"
    if not index_html.is_file():
        return False
    orig_text = index_html.read_text(encoding="utf-8", errors="replace")
    text = orig_text
    if 'name="google" content="notranslate"' not in text:
        text = re.sub(
            r"(<head[^>]*>)",
            r'\1\n<meta name="google" content="notranslate">',
            text,
            count=1,
            flags=re.IGNORECASE,
        )
    if _I18N_GUARD_MARKER not in text:
        text = re.sub(
            r"(<head[^>]*>)",
            lambda m: m.group(1) + "\n" + _I18N_GUARD_SCRIPT,
            text,
            count=1,
            flags=re.IGNORECASE,
        )
    if _BROWSER_DISPLAY_MARKER not in text:
        text = re.sub(
            r"(<head[^>]*>)", lambda m: m.group(1) + "\n" + _BROWSER_DISPLAY_SCRIPT,
            text, count=1, flags=re.IGNORECASE,
        )
    if 'translate="no"' not in text:
        text = re.sub(
            r"<html\b([^>]*)>",
            lambda m: f'<html{m.group(1)} translate="no" class="notranslate">' if "class=" not in m.group(1) else f'<html{m.group(1)} translate="no">',
            text,
            count=1,
            flags=re.IGNORECASE,
        )

    # Refresh modulepreload links cleanly on every upgrade / hermes update so hashes never go stale.
    cleaned_text = re.sub(
        r'[ \t]*<link\b[^>]*data-hermes-fnos-preload="1"[^>]*>\r?\n?',
        "",
        text,
        flags=re.IGNORECASE,
    )
    preload_names, prefetch_names = _select_modulepreload_assets(dist_dir, cleaned_text)
    if (preload_names or prefetch_names) and re.search(r"</head>", cleaned_text, flags=re.IGNORECASE):
        asset_prefix = "./assets/" if "./assets/" in cleaned_text else "/assets/"
        hint_lines = [
            f'<link rel="modulepreload" crossorigin href="{asset_prefix}{name}" {_MODULEPRELOAD_MARKER}>'
            for name in preload_names
        ]
        hint_lines.extend(
            f'<link rel="prefetch" as="script" crossorigin href="{asset_prefix}{name}" {_MODULEPRELOAD_MARKER}>'
            for name in prefetch_names
        )
        preload_block = "\n".join(hint_lines)
        text = re.sub(
            r"[ \t]*(</head>)",
            lambda m: preload_block + "\n" + m.group(1),
            cleaned_text,
            count=1,
            flags=re.IGNORECASE,
        )
    else:
        text = cleaned_text

    if text != orig_text:
        atomic_text(index_html, text)
        return True
    return False


_PRECOMPRESS_EXTS = frozenset({".js", ".mjs", ".css", ".svg", ".ttf", ".otf", ".json", ".wasm"})
_PRECOMPRESS_MIN_BYTES = 1024
_PRECOMPRESS_SUBDIRS = ("assets", "fonts", "fonts-terminal", "ds-assets")


def precompress_webapp_dist(dist_dir: Path, emit) -> int:
    """Create level-9 .gz sidecars for static assets & fonts under dist-webapp once per upgrade.

    Served directly by _hermes_fnos_perf with zero runtime CPU cost on low-power ARM64 NAS devices.
    """
    created = 0
    for sub in _PRECOMPRESS_SUBDIRS:
        sub_dir = dist_dir / sub
        if not sub_dir.is_dir():
            continue
        for root_str, _, filenames in os.walk(sub_dir, followlinks=False):
            root_path = Path(root_str)
            for name in filenames:
                p = root_path / name
                if p.is_symlink() or p.suffix.lower() not in _PRECOMPRESS_EXTS:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_size < _PRECOMPRESS_MIN_BYTES:
                    continue
                gz_path = p.with_name(p.name + ".gz")
                try:
                    if gz_path.is_file() and gz_path.stat().st_mtime >= st.st_mtime:
                        continue
                    raw = p.read_bytes()
                    compressed = gzip.compress(raw, compresslevel=9)
                    if len(compressed) >= int(len(raw) * 0.92):
                        gz_path.unlink(missing_ok=True)
                        continue
                    tmp = p.with_name(p.name + ".gz.tmp")
                    tmp.write_bytes(compressed)
                    tmp.replace(gz_path)
                    created += 1
                except OSError:
                    continue
    if created:
        emit(f"已预压缩 {created} 个静态前端与字体资源 (.gz L9)，Web 端加载将零 CPU 压缩直出")
    return created


@lru_cache(maxsize=2)
def source_hash(install: Path, tools: Path, lib_dir: Path | None = None) -> str | None:
    """Use the exact upstream build inputs, including changes outside apps/desktop.

    The supervisor is short lived. Discard the result after any checkout change.
    """
    if not (install / 'scripts/build/freshness.mjs').is_file():
        return None
    try:
        facts = json.loads((tools / 'facts.json').read_text(encoding='utf-8'))
        node = tools / facts['packages']['node']['entry'] / 'bin/node'
        script = ('import {sourceHash} from "./scripts/build/freshness.mjs"; '
                  'console.log(sourceHash(process.cwd(), "webapp"))')
        env = os.environ.copy()
        if lib_dir and lib_dir.is_dir():
            # Some NAS images rely on libatomic shipped alongside the application.
            env['LD_LIBRARY_PATH'] = os.pathsep.join(filter(None, (str(lib_dir), env.get('LD_LIBRARY_PATH'))))
        result = subprocess.run([str(node), '--input-type=module', '-e', script], cwd=install, env=env,
                                capture_output=True, text=True, check=True, timeout=30)
        digest = result.stdout.strip()
        if not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('无效的源码摘要')
        return digest
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise RuntimeError('无法使用托管 Node 核对 Webapp 版本，请检查工具链后重试。') from exc


class _EntryAssets(HTMLParser):
    """Preload hints are not entry scripts. Ignore markup inside comments and JS."""

    def __init__(self):
        super().__init__()
        self.scripts = set()
        self.resources = set()

    def handle_starttag(self, tag, attrs):
        if tag not in ('script', 'link'):
            return
        attribute = 'src' if tag == 'script' else 'href'
        url = dict(attrs).get(attribute) or ''
        if not url or url.startswith(('//', '#')) or ':' in url:
            return
        name = url.partition('?')[0].partition('#')[0].removeprefix('./').removeprefix('/')
        self.resources.add(name)
        if tag == 'script' and name.endswith(('.js', '.mjs')):
            self.scripts.add(name)


def compatible(dist: Path, expected: str | None) -> bool:
    if not (dist / 'index.html').is_file() or (dist / '.hermes-stale').exists():
        return False
    try:
        receipt = dist / 'hermes-build.json'
        if expected is not None or receipt.exists():
            info = json.loads(receipt.read_text(encoding='utf-8'))
            if info['product'] != 'webapp' or info['inputs']['sourceHash'] != expected:
                return False
        html = (dist / 'index.html').read_text(encoding='utf-8')
        assets = _EntryAssets()
        assets.feed(html)
        assets.close()
        if not assets.scripts or '<html' not in html.lower():
            return False
        for name in assets.resources:
            path = dist / name
            if '..' in Path(name).parts or path.is_symlink() or not path.is_file() or not path.stat().st_size:
                return False
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def stage_renderer(archive: Path, dest: Path, expected: str | None, emit, *, full: bool = False) -> bool:
    """Publish a validated directory together with its stamp or restore the old pair."""
    parent = dest.parent
    parent.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent.parent, prefix='.webapp-') as tmp:
        work = Path(tmp)
        new = work / 'new'
        new.mkdir()
        if full:
            # Only the renderer is needed. Never install a second runtime to repair it.
            prefix = 'hermes-agent/apps/desktop/dist-webapp'
            with tarfile.open(archive, 'r|*') as tf:
                for entry in tf:
                    if entry.name.startswith(prefix + '/') and entry.isfile():
                        name = Path(entry.name).relative_to(prefix)
                        if '..' in name.parts:
                            raise RuntimeError('无效的前端资源路径')
                        entry.name = str(Path('dist-webapp') / name)
                        tf.extract(entry, path=new, **({'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}))
        else:
            with tarfile.open(archive, 'r:gz') as tf:
                extract_tar(tf, new, static=True)
        dist = new / dest.name
        if not compatible(dist, expected):
            emit('随包前端与当前源码不一致或资源不完整，保留现有目录。')
            return False
        patch_webapp_notranslate(dist)
        (new / '.archive-stamp').write_text((expected or 'legacy') + '\n', encoding='utf-8')
        # Keep the old copy out of temporary cleanup if restoring its name also fails.
        old = parent.parent / (work.name + '.previous')
        if parent.exists():
            parent.rename(old)
        try:
            new.rename(parent)
        except BaseException:
            if old.exists():
                old.rename(parent)
            raise
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
    emit('已装配与当前源码匹配的预编译 Webapp。')
    return True

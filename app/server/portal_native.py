"""Optional fnOS native bindings, loaded only in the isolated Gateway venv."""
from __future__ import annotations

from collections.abc import ItemsView, ValuesView
from functools import wraps
import importlib.util
import inspect
import json
import os
from pathlib import Path


def load_extension():
    app = os.environ.get("HERMES_APP_DIR")
    if not app:
        return None
    path = Path(app) / "runtime/lib/_fnos_catalog.abi3.so"
    try:
        spec = importlib.util.spec_from_file_location("_fnos_catalog", path)
        if not spec or not spec.loader:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except (ImportError, OSError, RuntimeError):
        return None


class _Models(dict):
    """Read-only models.dev table. Keep real ordered keys for dict-based consumers.

    The upstream iterator tests candidate IDs against dict records before reading
    fields. Give it a key-only view so a failed alias lookup decodes no records.
    """
    def __init__(self, catalog, provider):
        super().__init__(dict.fromkeys(catalog.ids(provider)))
        self.catalog = catalog
        self.provider = provider

    def __iter__(self):
        # Force dict(table) and {**table} through __getitem__, not dict's C copy.
        return super().__iter__()

    def __getitem__(self, key):
        if key not in self:
            raise KeyError(key)
        return json.loads(self.catalog.record(self.provider, key))

    def get(self, key, default=None):
        return self[key] if key in self else default

    def items(self):
        return ItemsView(self)

    def values(self):
        return ValuesView(self)

    def copy(self):
        return dict(self)

    def __eq__(self, other):
        return dict(self) == (dict(other) if isinstance(other, _Models) else other)

    def __ne__(self, other):
        return not self == other


class _ModelKeys:
    def __init__(self, models):
        self.models = models

    def get(self, key):
        return {} if key in self.models else None

    def items(self):
        return ((key, {}) for key in self.models)


def _stamp(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class _Registry(dict):
    def __init__(self, native, path):
        super().__init__()
        self.path = path
        self.stamp = _stamp(path.stat())
        catalog = native.Catalog(path)
        for name, metadata in catalog.providers():
            provider = json.loads(metadata)
            if "models" in provider:
                provider["models"] = _Models(catalog, name)
            self[name] = provider
        if self.stamp != _stamp(path.stat()):
            raise ValueError("registry changed during load")

    def _fnos_verified_file(self, path):
        # No need to decode and reserialize every model just to evict a disk snapshot.
        st = path.stat()
        return (path, st) if path == self.path and self.stamp == _stamp(st) else None


def install_catalog(mod, native, lowmem):
    """Preserve upstream network, retry, alias, override and corruption handling."""
    if getattr(mod, "_fnos_native", False) or not hasattr(native, "Catalog"):
        return False
    try:
        disk, entries, commit = mod._load_disk_cache, mod._iter_model_entries, mod._commit_registry
        inspect.signature(disk).bind()
        inspect.signature(entries).bind({}, "id", suffix_fallback=True, provider="")
        inspect.signature(commit).bind({}, etag="", where="")
        inspect.signature(mod.fetch_models_dev).bind(allow_network=False)
        lock = mod._models_dev_fetch_lock
    except (AttributeError, ValueError, TypeError):
        return False

    @wraps(disk)
    def load():
        try:
            registry = _Registry(native, mod._get_cache_path())
            if mod._validate_registry(registry):
                return registry
        except (AttributeError, OSError, TypeError, ValueError, RuntimeError):
            pass
        return disk()

    @wraps(entries)
    def iterate(models, *args, **kwargs):
        if not isinstance(models, _Models):
            yield from entries(models, *args, **kwargs)
            return
        for key, _ in entries(_ModelKeys(models), *args, **kwargs):
            yield key, models[key]

    @wraps(commit)
    def compact(data, *args, **kwargs):
        result = commit(data, *args, **kwargs)
        # The network response wins even when upstream silently failed to save it.
        if mod._models_dev_cache is data:
            verified = lowmem._verified_registry_file(mod, data)
            if verified is not None:
                path, before = verified
                try:
                    registry = _Registry(native, path)
                    if registry.stamp == _stamp(before) and mod._models_dev_cache is data:
                        mod._models_dev_cache = registry
                except (AttributeError, OSError, TypeError, ValueError, RuntimeError):
                    pass
        return result

    # Install the existing single-flight disk loader at import, not on the first GC tick.
    lowmem._ensure_models_dev_access_hook()
    fetch = mod.fetch_models_dev

    @wraps(fetch)
    def current(*args, **kwargs):
        cache = mod._models_dev_cache
        if isinstance(cache, _Registry):
            try:
                changed = cache.stamp != _stamp(cache.path.stat())
            except OSError:
                changed = False  # upstream can still serve a stale snapshot offline
            if changed and lock.acquire(blocking=False):
                try:
                    if mod._models_dev_cache is cache:
                        mod._models_dev_cache = {}
                        mod._models_dev_cache_time = 0
                finally:
                    lock.release()
        return fetch(*args, **kwargs)

    mod._load_disk_cache = load
    mod._iter_model_entries = iterate
    mod._commit_registry = compact
    mod.fetch_models_dev = current
    mod._fnos_native = True
    return True

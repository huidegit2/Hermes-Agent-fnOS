"""Gateway model picker memoization and bounded context length probes."""

from __future__ import annotations

from collections import OrderedDict
from contextvars import copy_context
from functools import wraps
import importlib
import os
import sys
import threading
import time

_MODEL_PROBE_CACHE_TTL_S = 600.0
_MODEL_PROBE_GENERATION = 0

# REST and WebSocket pickers call the same synchronous inventory builder.
# Thread-local state cannot propagate to background pricing refreshes.
_picker = threading.local()


def patch_model_info_read(module) -> None:
    """Avoid queuing model/info behind unrelated catalog and settings operations."""
    original = getattr(module, "_load_config_scoped", None)
    scope = getattr(module, "_config_profile_scope", None)
    code = getattr(original, "__code__", None)
    if (not callable(scope) or not callable(getattr(module, "load_config", None))
            or getattr(code, "co_names", ()) != ("_profile_scope", "load_config")
            or code.co_argcount != 1 or code.co_kwonlyargcount):
        return

    @wraps(original)
    def read(profile):
        with scope(profile):
            return module.load_config()

    module._load_config_scoped = read


def patch_picker_inventory(module, log) -> None:
    build = getattr(module, "build_model_options_payload", None)
    if not callable(build) or getattr(build, "_fnos_picker", False):
        return

    @wraps(build)
    def wrapped(*args, **kwargs):
        previous = getattr(_picker, "current", None)
        normal = not (kwargs.get("refresh") or kwargs.get("picker_usage"))
        _picker.current = ({}, {}) if normal else None
        start = time.monotonic()
        try:
            return build(*args, **kwargs)
        finally:
            _picker.current = previous
            elapsed = time.monotonic() - start
            if elapsed >= 0.5:
                kind = "usage" if kwargs.get("picker_usage") else "open" if normal else "refresh"
                log(f"picker_ms={round(elapsed * 1000)} kind={kind}")

    wrapped._fnos_picker = True
    module.build_model_options_payload = wrapped


def patch_picker_metadata(module) -> None:
    """Reuse provider-to-catalog aliases for one immutable picker config snapshot."""
    resolve = getattr(module, "_models_dev_id", None)
    if not callable(resolve) or getattr(resolve, "_fnos_picker", False):
        return

    @wraps(resolve)
    def lookup(provider, *, config=None):
        current = getattr(_picker, "current", None)
        if current is None or config is None or not isinstance(provider, str):
            return resolve(provider, config=config)
        registry_key = getattr(sys.modules.get("providers"), "bound_registry_key", None)
        if not callable(registry_key):
            return resolve(provider, config=config)
        # Registration and plugin rescans change the generation. A different
        # profile must never inherit the catalog alias of the launch home.
        key = registry_key(), provider
        memo = current[0]
        hit = memo.get(key)
        if hit is not None and hit[0] is config:
            return hit[1]
        result = resolve(provider, config=config)
        memo[key] = config, result
        return result

    lookup._fnos_picker = True
    module._models_dev_id = lookup


def patch_picker_providers(module, config_stamp) -> None:
    # The overlay and canonical passes both examine absent providers. Reuse
    # negative display checks only; never cache an authorization or a pool.
    check = getattr(module, "_credential_pool_is_usable", None)
    if not callable(check) or getattr(check, "_fnos_picker", False):
        return

    @wraps(check)
    def usable(provider, **kwargs):
        current = getattr(_picker, "current", None)
        if (current is None or kwargs != {"for_picker": True} or not isinstance(provider, str)):
            return check(provider, **kwargs)
        scope = getattr(sys.modules.get("agent.secret_scope"), "current_secret_scope", None)
        stamp = config_stamp()
        if not callable(scope) or not stamp or not stamp[0]:
            return check(provider, **kwargs)
        owner = scope()
        missing = current[1]
        key = stamp, provider
        if key in missing and missing[key] is owner:
            return False
        result = check(provider, **kwargs)
        if result is False:
            missing[key] = owner
        return result

    usable._fnos_picker = True
    module._credential_pool_is_usable = usable

    discover = getattr(module, "_discover_endpoint_models", None)
    if not callable(discover):
        return

    @wraps(discover)
    def discover_for_picker(*args, **kwargs):
        # Use upstream's 1.5s discovery timeout only when saved models are
        # available as a fallback. Refresh and empty catalogs keep the full 5s.
        if (getattr(_picker, "current", None) is not None and len(args) == 4
                and args[3] is True and kwargs.get("probe_live") is True
                and kwargs.get("fast_custom_probe") is False):
            kwargs["fast_custom_probe"] = True
        return discover(*args, **kwargs)

    module._discover_endpoint_models = discover_for_picker


def invalidate_probes() -> None:
    """Detach in-flight lookups so only results from the new generation can be cached."""
    global _MODEL_PROBE_GENERATION
    _MODEL_PROBE_GENERATION += 1


def patch_model_info_probe(*, cache_ttl: float, config_stamp, clock) -> None:
    """Let quick lookups finish inline; retain slow results for the next model-info read."""
    try:
        models_mod = importlib.import_module("hermes_cli.web_routers.models")
    except Exception:
        return

    orig_probe = getattr(models_mod, "_bounded_context_length_probe", None)
    if not callable(orig_probe) or getattr(orig_probe, "_fnos_cached", False):
        return
    # Keep the old bounded path for unresolvable profiles and upstream versions
    # without a separate resolver. Never wrap a timed-out Future in another pool.
    resolver = getattr(models_mod, "_context_length_with_endpoint_key", None)
    if callable(resolver):
        import inspect
        try:
            inspect.signature(resolver).bind("model", {}, "url", "provider", None)
        except (TypeError, ValueError):
            resolver = None  # Upstream changed its private helper; keep the bounded API.
    try:
        budget = float(os.environ.get("HERMES_FNOS_MODEL_PROBE_BUDGET_S", ""))
    except ValueError:
        budget = 0.0
    if not 0.01 <= budget <= 10.0:
        budget = 0.08 if callable(resolver) and cache_ttl > 0 else 2.0
    if hasattr(models_mod, "_MODEL_INFO_PROBE_BUDGET_S"):
        models_mod._MODEL_INFO_PROBE_BUDGET_S = budget
    if cache_ttl <= 0:
        return

    from concurrent.futures import Future, TimeoutError as ProbeTimeout
    cache = OrderedDict()
    pending = {}
    lock = threading.Lock()

    def run(key, future, args):
        value = 0
        try:
            result = (resolver if callable(resolver) else orig_probe)(*args)
            if isinstance(result, int) and result > 0:
                value = result
        except Exception:
            # Same unknown value as the route. Do not log endpoint URLs or credentials.
            pass
        finally:
            with lock:
                pending.pop(key, None)
                if key[0] == _MODEL_PROBE_GENERATION:
                    ttl = _MODEL_PROBE_CACHE_TTL_S if value else 5.0
                    cache[key] = (clock() + ttl, value)
                    if len(cache) > 32:
                        cache.popitem(last=False)
            future.set_result(value)

    def _cached_probe(model: str, model_cfg, base_url: str, provider: str, profile=None) -> int:
        stamp = config_stamp(profile)
        if stamp is None:
            return orig_probe(model, model_cfg, base_url, provider, profile)
        # A refresh gets a new generation. A changed profile/config gets a new
        # stamp, even while an old worker is still resolving its endpoint.
        key = (_MODEL_PROBE_GENERATION, str(model or ""), str(base_url or ""),
               str(provider or ""), profile, stamp)
        with lock:
            hit = cache.get(key)
            if hit is not None and hit[0] > clock():
                cache.move_to_end(key)
                return hit[1]
            future = pending.get(key)
            leader = future is None
            if leader:
                if len(pending) >= 2:
                    return 0  # No queue of stale profile contexts on a small NAS.
                future = pending[key] = Future()
        if leader:
            args = (model, model_cfg, base_url, provider, profile)
            if not callable(resolver):
                run(key, future, args)
            else:
                try:
                    threading.Thread(target=copy_context().run, args=(run, key, future, args),
                                     name="fnos-model-probe", daemon=True).start()
                except RuntimeError:
                    with lock:
                        pending.pop(key, None)
                    future.set_result(0)
        try:
            return future.result(timeout=budget)
        except ProbeTimeout:
            return 0

    _cached_probe._fnos_cached = True
    models_mod._bounded_context_length_probe = _cached_probe

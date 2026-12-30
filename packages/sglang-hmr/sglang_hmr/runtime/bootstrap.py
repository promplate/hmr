"""Install pyth-on-line HMR, start watching, and publish from watcher thread.

This never touches SGLang's model weights, compiled kernels, scheduler, or entrypoint.
It only re-executes two Python modules on disk change, nothing else.

Unlike vLLM, SGLang has no middleware/worker-extension hooks for request-boundary
publication. The watcher thread publishes directly after syntax preflight, with no
in-flight interlock. The example waits for publication to complete before the
next real API request observes new code.
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from watchfiles import Change, watch

from . import telemetry
from .scope import Manifest, build_manifest, load_manifest, syntax_preflight
from .telemetry import event

_INSTALL_LOCK = threading.Lock()
_INSTALLED = False
_STATE_LOCK = threading.RLock()
_SYNC_LOCK = threading.RLock()
_PENDING: dict[Path, dict[str, Any]] = {}
_MANIFEST: Manifest | None = None
_WATCH_STOP = threading.Event()
_WATCH_THREAD: threading.Thread | None = None
_WATCHER_ERROR: str | None = None


def install() -> None:
    global _INSTALLED, _MANIFEST
    with _INSTALL_LOCK:
        if _INSTALLED:
            return
        source_root_raw = os.environ.get("HMR_SGLANG_SOURCE_ROOT")
        if not source_root_raw:
            raise RuntimeError("HMR_SGLANG_SOURCE_ROOT is required but not set")
        source_root = Path(source_root_raw).resolve()
        manifest_path_raw = os.getenv("HMR_SGLANG_MANIFEST")
        manifest = load_manifest(Path(manifest_path_raw), source_root) if manifest_path_raw else build_manifest(source_root)
        _MANIFEST = manifest

        include_paths = [str((source_root / relative).resolve()) for relative in manifest.reactive_paths]

        from reactivity.hmr.core import patch_meta_path

        patch_meta_path(includes=include_paths)

        event("hmr_installed", includes=include_paths, manifest_paths=list(manifest.reactive_paths))
        _start_watcher()
        atexit.register(_stop_watcher)
        if register_at_fork := getattr(os, "register_at_fork", None):
            register_at_fork(after_in_child=_after_fork)
        _INSTALLED = True


def _start_watcher() -> None:
    global _WATCH_STOP, _WATCH_THREAD
    _WATCH_STOP = threading.Event()
    _WATCH_THREAD = threading.Thread(target=_watch, name="sglang-hmr-watch", daemon=True)
    _WATCH_THREAD.start()


def _after_fork() -> None:
    """A forked child inherits `_INSTALLED` but not the watcher thread, nor unlocked locks."""
    global _INSTALL_LOCK, _STATE_LOCK, _SYNC_LOCK, _WATCHER_ERROR
    _INSTALL_LOCK, _STATE_LOCK, _SYNC_LOCK = threading.Lock(), threading.RLock(), threading.RLock()
    _WATCHER_ERROR = None  # the parent's failure says nothing about this child's fresh watcher
    telemetry.reset_after_fork()
    _start_watcher()
    event("watcher_restarted_after_fork", pid=os.getpid())


def _stop_watcher() -> None:
    _WATCH_STOP.set()
    thread = _WATCH_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)


def _watch() -> None:
    global _WATCHER_ERROR
    assert _MANIFEST is not None
    source_root = _MANIFEST.source_root
    try:
        # Watch the directory so replacing a file on save doesn't detach its inotify watch.
        watch_paths = {source_root / relative for relative in _MANIFEST.reactive_paths}
        retry_hook = False
        for changes in watch(
            *{path.parent for path in watch_paths},
            recursive=False,
            watch_filter=lambda _, raw: Path(raw) in watch_paths,
            debounce=int(os.getenv("HMR_SGLANG_DEBOUNCE_MS", "300")),
            step=50,
            stop_event=_WATCH_STOP,
            yield_on_timeout=True,
            rust_timeout=1000,
        ):
            if not changes and not retry_hook:
                continue
            now = time.monotonic()
            with _STATE_LOCK:
                for change, raw in changes:
                    if change is Change.deleted:
                        continue
                    path = Path(raw).resolve()
                    try:
                        rel = path.relative_to(source_root).as_posix()
                    except ValueError:
                        continue
                    if rel not in _MANIFEST.reactive_paths:
                        continue
                    _PENDING[path] = {"path": rel, "seen_at": now}
                    event("source_change", path=rel)
            # Retry a transient hook failure once while idle. Broken source must wait for an edit.
            result = sync_pending()
            retry_hook = bool(changes and result.get("hook_failed"))
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        _WATCHER_ERROR = error
        event("watcher_failed", error=error)


def _load_handle(module):
    """The loader is private on purpose; `uvicorn-hmr` reaches it by the same name-mangled route.

    Read off the class, not the instance: on an instance the mangled name resolves against the
    module's own namespace dict instead of the descriptor.
    """
    from reactivity.hmr.core import ReactiveModule

    descriptor = ReactiveModule.__load if TYPE_CHECKING else ReactiveModule._ReactiveModule__load  # noqa: SLF001
    return descriptor.__get__(module, ReactiveModule)


def _reload_module(module, load):
    # The loader rereads the file after preflight and returns normally on SyntaxError.
    # HMR 0.7 runs disposal hooks only after compiling that second read successfully.
    compiled = False

    def mark_compiled():
        nonlocal compiled
        compiled = True

    hooks = object.__getattribute__(module, "_ReactiveModule__hooks")
    hooks.append(mark_compiled)
    try:
        load.invalidate()
        load()
        if not compiled:
            raise RuntimeError(f"HMR could not compile {module.__file__} after preflight")
    finally:
        if not compiled:
            hooks.remove(mark_compiled)


def _reload_modules(modules, path_map):
    """Reload the provider and its from-import consumers as one batch of name bindings."""
    from reactivity.hmr.core import HMR_CONTEXT

    loads = [_load_handle(module) for module in modules]
    snapshots = []
    for module, load in zip(modules, loads, strict=True):
        # Functions keep their original globals dict. The proxy also tracks which names exist.
        attrs = object.__getattribute__(module, "__dict__")
        proxy = attrs["_ReactiveModule__namespace_proxy"]
        # HMR 0.7.0 doesn't store compiler flags on the module.
        metadata = {key: attrs[key] for key in ("__doc__", "_ReactiveModule__flags") if key in attrs}
        snapshots.append((module.__dict__.copy(), set(proxy), metadata, load.dirty, set(load.dependencies)))

    batch = HMR_CONTEXT.batch()
    with batch:
        try:
            for module, load in zip(modules, loads, strict=True):
                _reload_module(module, load)
            # These consumers already read the new bindings. A second invalidation would let an
            # attribute read execute a later consumer-only edit outside the manifest's auto_paths.
            batch.callbacks.difference_update(loads)
            # Flush here so a subscriber exception still rolls back both modules.
            batch.flush()
        except BaseException:
            for module, load, snapshot in zip(modules, loads, snapshots, strict=True):
                namespace, names, metadata, load.dirty, dependencies = snapshot
                for key in module.__dict__.keys() - namespace.keys():
                    del module.__dict__[key]
                module.__dict__.update(namespace)
                attrs = object.__getattribute__(module, "__dict__")
                attrs.update(metadata)
                for key, signal in attrs["_ReactiveModule__namespace_proxy"]._keys.items():  # noqa: SLF001
                    signal.set(key in names)
                load.dispose()
                for dependency in dependencies:
                    dependency.subscribers.add(load)
                    load.dependencies.add(dependency)
            batch.callbacks.clear()
            raise
    return sorted(candidate.__name__ for candidate in path_map.values() if _load_handle(candidate).dirty)


def sync_pending() -> dict[str, Any]:
    """Publish queued changes from watcher thread. No request-boundary interlock."""
    if not _INSTALLED:
        return {"installed": False, "published": [], "rejected": []}

    from reactivity.hmr.core import get_path_module_map
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks

    published: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    with _SYNC_LOCK:
        with _STATE_LOCK:
            items = list(_PENDING.items())
            _PENDING.clear()
        if not items:
            return {"installed": True, "published": [], "rejected": []}

        assert _MANIFEST is not None
        path_map = get_path_module_map()

        retry: list[tuple[Path, dict[str, Any]]] = []
        try:
            # Earlier pre-hooks may need cleanup even when a later hook fails.
            try:
                call_pre_reload_hooks()
            except Exception as exc:
                error = f"pre-reload hook failed: {type(exc).__name__}: {exc}"
                _requeue(items)
                event("rejected", error=error, paths=[record["path"] for _, record in items])
                return {"installed": True, "published": [], "rejected": [{**record, "error": error} for _, record in items], "hook_failed": True}

            for path, record in items:
                rel = record["path"]
                if rel not in _MANIFEST.auto_paths:
                    rejected.append({**record, "error": "not in manifest auto_paths"})
                    continue
                # The loader reports SyntaxError via sys.excepthook and returns normally.
                ok, error = syntax_preflight(*(_MANIFEST.path_for(relative) for relative in _MANIFEST.reactive_paths))
                if not ok:
                    retry.append((path, record))
                    rejected.append({**record, "error": error, "retryable": True})
                    continue

                # An alias imported later can replace the path index without replacing the
                # module used by the request path. Check both identities before publishing.
                dependents = _MANIFEST.forced_dependents.get(rel, ())
                modules = []
                for name in (rel.removeprefix("python/").removesuffix(".py").replace("/", "."), *dependents):
                    expected = _MANIFEST.path_for(f"python/{name.replace('.', '/')}.py").resolve()
                    module = path_map.get(expected)
                    if module is None or module is not sys.modules.get(name) or module.__name__ != name or not module.__file__ or Path(module.__file__).resolve() != expected:
                        rejected.append({**record, "error": f"{name!r} is not loaded from this source root at {expected}"})
                        break
                    modules.append(module)
                else:
                    try:
                        dirty_dependents = _reload_modules(modules, path_map)
                    except Exception as exc:
                        retry.append((path, record))
                        rejected.append({**record, "error": f"{type(exc).__name__}: {exc}", "retryable": True})
                    else:
                        published.append({**record, "mode": "eager", "dirty_dependents": dirty_dependents, "forced_dependents_reexecuted": list(dependents)})
        finally:
            if retry:
                _requeue(retry)
            # Post-hooks always run, so user code that took a lock in the pre-hook can release it.
            # A raising post-hook must not erase the publication that already happened, so its
            # failure is reported as its own event rather than reclassifying anything above.
            try:
                call_post_reload_hooks()
            except Exception as exc:
                event("post_reload_hook_failed", error=f"{type(exc).__name__}: {exc}")

    for item in published:
        event("published", **item)
    for item in rejected:
        event("rejected", **item)
    return {"installed": True, "published": published, "rejected": rejected}


def _requeue(items: list[tuple[Path, dict[str, Any]]]) -> None:
    """Put drained changes back, without clobbering a newer edit the watcher saw meanwhile."""
    with _STATE_LOCK:
        for path, record in items:
            _PENDING.setdefault(path, record)


def state() -> dict[str, Any]:
    with _STATE_LOCK:
        pending = list(_PENDING.values())
    thread = _WATCH_THREAD
    watching = thread is not None and thread.is_alive()
    # `installed` alone would still read True after the watcher thread died, i.e. a process that
    # can no longer see any edit would look healthy. `healthy` is what a caller should assert on.
    return {
        "installed": _INSTALLED,
        "watching": watching,
        "watcher_error": _WATCHER_ERROR,
        "healthy": _INSTALLED and watching and _WATCHER_ERROR is None,
        "pending": pending,
        "manifest": _MANIFEST.as_dict() if _MANIFEST else None,
        "telemetry": telemetry.snapshot(),
    }

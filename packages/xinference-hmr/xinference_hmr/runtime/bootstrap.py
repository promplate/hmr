"""Install pyth-on-line HMR in the process that owns a loaded model, and publish at actor boundaries.

This never touches model weights, the tokenizer, the loaded `torch.nn.Module`, the
`ModelActor` instance, or the model object's class. It only re-executes one Python
module on disk change, nothing else.

Publication is driven by `.actor`, which wraps `ModelActor.__on_receive__`. That is
the actor's own request boundary inside the sub-pool process -- not the REST layer
and not the supervisor.
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any, NamedTuple

# Imported here, not inside the watcher thread: a missing `watchfiles` must fail the
# install instead of dying in a thread and leaving `installed: True` with nothing watched.
from watchfiles import Change, watch

from . import telemetry
from .scope import TARGET, Manifest, ScopeError, build_manifest, load_manifest, sha256, syntax_preflight
from .telemetry import active_scopes, event

_INSTALL_LOCK = threading.Lock()
_INSTALLED = False
_STATE_LOCK = threading.RLock()
_SYNC_LOCK = threading.RLock()
_PENDING: dict[Path, dict[str, Any]] = {}
_MANIFEST: Manifest | None = None
_WATCH_STOP = threading.Event()
_WATCH_THREAD: threading.Thread | None = None
_WATCHER_FAILED = False
_WATCHER_RESTARTS = 0
_FILE_DIGESTS: dict[str, str] = {}  # relative path -> the content digest this process last accounted for
DEFAULT_MAX_WATCHER_RESTARTS = 3


def max_watcher_restarts() -> int:
    """How many times a dead watcher may be restarted, overridable via `HMR_XINFERENCE_MAX_WATCHER_RESTARTS`.

    Bounded on purpose: a watcher failing for a reason that is still true (an unmounted source
    root) would otherwise be restarted once per request forever. `0` disables recovery, making the
    first failure terminal. A negative or unparsable value falls back to the default.
    """
    raw = os.getenv("HMR_XINFERENCE_MAX_WATCHER_RESTARTS")
    if not raw:
        return DEFAULT_MAX_WATCHER_RESTARTS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_WATCHER_RESTARTS
    return value if value >= 0 else DEFAULT_MAX_WATCHER_RESTARTS


def install_from_env() -> None:
    global _INSTALLED, _MANIFEST
    with _INSTALL_LOCK:
        if _INSTALLED:
            return
        source_root_raw = os.environ.get("HMR_XINFERENCE_SOURCE_ROOT")
        if not source_root_raw:
            raise RuntimeError("HMR_XINFERENCE_SOURCE_ROOT is required but not set")
        source_root = Path(source_root_raw).resolve()
        manifest_path_raw = os.getenv("HMR_XINFERENCE_MANIFEST")
        manifest = load_manifest(Path(manifest_path_raw), source_root) if manifest_path_raw else build_manifest(source_root)
        _MANIFEST = manifest

        include_paths = [str((source_root / relative).resolve()) for relative in manifest.reactive_paths]

        from reactivity.hmr.core import get_path_module_map, patch_meta_path

        # A finder cannot intercept an import that was already cached by sitecustomize.
        cached = sys.modules.get(TARGET.removesuffix(".py").replace("/", "."))
        if cached is not None and get_path_module_map().get(source_root / TARGET) is not cached:
            raise ScopeError(f"{TARGET} was imported before HMR and is not reactive")
        patch_meta_path(includes=include_paths)

        event("hmr_installed", pid=os.getpid(), includes=include_paths, manifest_paths=list(manifest.reactive_paths))
        # Baseline for the rescan a watcher restart performs: without it, edits made while no
        # watcher was running could not be distinguished from files nobody has touched.
        _reset_digest_baseline(manifest)
        _start_watcher()
        atexit.register(_stop_watcher)
        if register_at_fork := getattr(os, "register_at_fork", None):
            register_at_fork(after_in_child=_after_fork)
        _INSTALLED = True


def _start_watcher() -> Future[list[str]]:
    global _WATCH_STOP, _WATCH_THREAD
    ready: Future[list[str]] = Future()
    _WATCH_STOP = threading.Event()
    _WATCH_THREAD = threading.Thread(target=_watch, args=(ready,), name="xinference-hmr-watch", daemon=True)
    _WATCH_THREAD.start()
    return ready


def _digests_on_disk(manifest: Manifest) -> list[tuple[str, str, Path]]:
    """Hash every watched file, omitting the ones that cannot be read.

    Omitted rather than raising: both callers run on the recovery path, where a source root that
    has gone away is exactly the failure being recovered from, and a digest that cannot be taken
    must not turn recovery into a second exception. Omitting also needs no sentinel -- a missing
    entry compares unequal to any later digest, so a file that becomes readable again is caught by
    the same test that catches an edit.

    Hashing happens here, outside `_STATE_LOCK`, on purpose. That lock is what the watcher thread
    takes to record a change, so holding it across one `read_bytes` per watched file would block the
    thread recovery has just restarted -- on a slow or stalled filesystem, exactly the case recovery
    runs in, for as long as the read takes.
    """
    digests: list[tuple[str, str, Path]] = []
    for relative in manifest.reactive_paths:
        path = manifest.path_for(relative)
        try:
            digests.append((relative, sha256(path), path.resolve()))
        except (ScopeError, OSError):
            continue
    return digests


def _reset_digest_baseline(manifest: Manifest) -> None:
    """Record the on-disk content of every watched file as already accounted for."""
    digests = _digests_on_disk(manifest)
    with _STATE_LOCK:
        _FILE_DIGESTS.clear()
        _FILE_DIGESTS.update({relative: digest for relative, digest, _ in digests})


def _rescan_after_gap(manifest: Manifest) -> tuple[list[str], set[Path]]:
    """Queue changed files and return both the missed edits and the paths successfully read.

    This is what makes a restart honest. While no watcher was running, nothing observed the
    filesystem, and an edit made in that window will never be announced again: the file is not
    touched a second time and `watch()` reports changes from the moment it starts, not from the
    moment the previous one died. Comparing content is the only way to notice those edits, so the
    gap costs one hash per watched file instead of a silently missed publication.

    A digest taken before the lock can only be stale in the direction that is already handled: an
    edit landing between the hash and the compare is one the restarted watcher observes and queues
    itself, and `setdefault` below keeps that fresher record.
    """
    digests = _digests_on_disk(manifest)
    missed: list[str] = []
    now = time.monotonic()
    with _STATE_LOCK:
        for relative, digest, resolved in digests:
            if _FILE_DIGESTS.get(relative) != digest:
                _FILE_DIGESTS[relative] = digest
                # `setdefault`: a record the watcher queued for this path is newer than this one.
                _PENDING.setdefault(resolved, {"path": relative, "seen_at": now, "source": "rescan"})
                missed.append(relative)
    return missed, {path for _, _, path in digests}


def _recovery_exhausted(*, watcher_failed: bool, restarts: int) -> bool:
    """Whether the watcher is dead for good: failed, with the restart budget spent.

    One predicate, because `sync_pending` refuses to publish on it and `state()` reports it, and
    two copies of `>=` against a budget the environment can change would be free to disagree.

    `restarts` counts *consecutive* failed recoveries, not a process lifetime total: see
    `_recover_watcher`, which zeroes it once a boundary observes a watcher that held.
    """
    return watcher_failed and restarts >= max_watcher_restarts()


def _watcher_needs_recovery() -> bool:
    """Whether nothing is currently observing the filesystem on our behalf.

    Two distinct ways that happens, and the flag alone only covers the first. `_watch` raising
    sets `_WATCHER_FAILED`; a thread that ends without raising -- `watch()` returning on its own,
    or the thread dying for a reason it never got to report -- leaves the flag `False` while the
    process is just as blind. `_WATCH_STOP` distinguishes both from the deliberate shutdown
    `_stop_watcher` performs at exit and before a restart, which must not be "recovered" from.
    """
    with _STATE_LOCK:
        if _WATCHER_FAILED:
            return True
    if _WATCH_STOP.is_set():
        return False
    thread = _WATCH_THREAD
    return thread is not None and not thread.is_alive()


def _recover_watcher() -> dict[str, Any]:
    """Restart a watcher that is no longer watching and queue whatever changed while it was gone.

    Called from the actor boundary, never from the watcher thread: the thread that died cannot
    restart itself, and doing this at the boundary means recovery happens on the same path that
    publishes, under the same lock discipline. Returns the outcome so the caller can report it
    instead of guessing.
    """
    global _WATCHER_FAILED, _WATCHER_RESTARTS
    # Checked before `_INSTALL_LOCK`: this runs at every request boundary, and the healthy answer
    # must not serialise boundaries behind the lock `install_from_env` holds.
    if not _watcher_needs_recovery():
        with _STATE_LOCK:
            # A boundary that observes a live watcher is proof the previous recovery held, so the
            # budget is handed back here. Without this the counter is a process-lifetime total: a
            # server that recovered three *transient* stalls (an NFS hiccup, an editor's atomic
            # rename storm) days apart would refuse to recover the fourth and disable HMR for good
            # while its watcher was healthy the entire time in between. The budget exists to stop a
            # cause that is *still true* from being retried once per request, and that case is
            # unaffected: a watcher dying before any boundary sees it alive never reaches this line,
            # so consecutive failures still exhaust it.
            _WATCHER_RESTARTS = 0
            return {"attempted": False, "recovered": True, "restarts": 0, "missed": []}
    with _INSTALL_LOCK:
        with _STATE_LOCK:
            if not _watcher_needs_recovery():  # another boundary recovered it while this one waited
                return {"attempted": False, "recovered": True, "restarts": _WATCHER_RESTARTS, "missed": []}
            budget = max_watcher_restarts()
            if budget <= _WATCHER_RESTARTS:
                # Terminal: the failure has outlived its budget, so this stays fail-closed rather
                # than restarting once per request against a cause that is evidently still true.
                return {"attempted": False, "recovered": False, "exhausted": True, "restarts": _WATCHER_RESTARTS, "missed": []}
            _WATCHER_RESTARTS += 1
            attempt = _WATCHER_RESTARTS
        _stop_watcher()  # the dead thread may still be joinable; a stale `_WATCH_STOP` must not stop the new one
        with _STATE_LOCK:
            _WATCHER_FAILED = False  # cleared before the start: a thread that dies immediately sets it again
        ready = _start_watcher()
        try:
            missed = ready.result(timeout=5)
        except TimeoutError:
            # The watcher still reconciles on its first tick, even if the filesystem is slow.
            missed = []
        thread = _WATCH_THREAD
        alive = thread is not None and thread.is_alive()
        with _STATE_LOCK:
            failed_again = _WATCHER_FAILED
        recovered = ready.done() and alive and not failed_again
        event("watcher_recovery", attempt=attempt, budget=budget, recovered=recovered, missed=missed)
        return {"attempted": True, "recovered": recovered, "restarts": attempt, "missed": missed}


def _after_fork() -> None:
    """A forked child inherits `_INSTALLED` but not the watcher thread, nor unlocked locks.

    Without this, a forked child reports HMR as installed while nothing is ever queued (its
    watcher does not exist), and any lock a parent thread held at fork time stays locked
    forever. Xinference's local deploy sets the `spawn` start method, where this never runs.
    """
    global _INSTALL_LOCK, _STATE_LOCK, _SYNC_LOCK, _WATCHER_FAILED, _WATCHER_RESTARTS
    _INSTALL_LOCK, _STATE_LOCK, _SYNC_LOCK = threading.Lock(), threading.RLock(), threading.RLock()
    _WATCHER_FAILED = False  # the child starts its own watcher below, so a parent's failure is not inherited
    _WATCHER_RESTARTS = 0  # and neither is the parent's spent recovery budget
    telemetry.reset_after_fork()
    _start_watcher()
    event("watcher_restarted_after_fork", pid=os.getpid())


def _stop_watcher() -> None:
    _WATCH_STOP.set()
    thread = _WATCH_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=5)


def _watch(ready: Future[list[str]]) -> None:
    global _WATCHER_FAILED
    assert _MANIFEST is not None
    source_root = _MANIFEST.source_root
    try:
        # Editors can replace a file on save. Watch its directory so the next save
        # still reaches us after the original inode disappears.
        watch_paths = {source_root / relative for relative in _MANIFEST.reactive_paths}
        revisions = {path: _revision(path) for path in watch_paths}
        for changes in watch(
            *sorted({path.parent for path in watch_paths}),
            recursive=False,
            watch_filter=None,
            debounce=int(os.getenv("HMR_XINFERENCE_DEBOUNCE_MS", "300")),
            step=50,
            rust_timeout=100,
            yield_on_timeout=True,
            stop_event=_WATCH_STOP,
        ):
            # watch() registers lazily. Its first yield (including a timeout) closes the gap
            # between the previous observation and registration, even on an idle directory.
            if not ready.done():
                missed, scanned = _rescan_after_gap(_MANIFEST)
                # An edit made before registration gets no event. Retry it on timeout
                # if the rescan could stat the file but could not read its contents.
                for path in watch_paths - scanned:
                    revisions[path] = None
                ready.set_result(missed)
            # Polling can miss consecutive saves within one second. Check metadata
            # even on timeouts, but avoid hashing unchanged files on every tick.
            notified = {Path(raw) for change, raw in changes if change is not Change.deleted}
            now = time.monotonic()
            observed: list[tuple[Path, str, str]] = []
            for watched in watch_paths:
                revision = _revision(watched)
                if revision == revisions[watched] and watched not in notified:
                    continue
                if revision is None:
                    continue
                path = watched.resolve()
                try:
                    rel = path.relative_to(source_root).as_posix()
                except ValueError:
                    continue
                if rel not in _MANIFEST.reactive_paths:
                    continue
                try:
                    digest = sha256(path)
                except (ScopeError, OSError):
                    revisions[watched] = None
                    continue
                # A transient read failure must leave this revision eligible for the next poll.
                revisions[watched] = revision
                observed.append((path, rel, digest))
            if not observed:
                continue
            with _STATE_LOCK:
                for path, rel, digest in observed:
                    if _FILE_DIGESTS.get(rel) == digest:
                        continue
                    _FILE_DIGESTS[rel] = digest
                    _PENDING[path] = {"path": rel, "seen_at": now}
                    event("source_change", path=rel)
    except Exception as exc:
        with _STATE_LOCK:
            _WATCHER_FAILED = True
        event("watcher_failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        if not ready.done():
            ready.set_result([])


def _revision(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns


def _load_handle(module):
    """Access the intentionally private loader from a core-owned frame."""
    from reactivity.hmr import core

    helper = getattr(core, "_hmr_probe_load", None)
    if helper is None:
        namespace = core.__dict__
        exec("def _hmr_probe_load(module):\n    return module.load\n", namespace)
        helper = namespace["_hmr_probe_load"]
    return helper(module)


def _module_name(module) -> str:
    return object.__getattribute__(module, "__name__")


def _is_source_read_error(exc: OSError, load) -> bool:
    # A read can fail after open() without setting OSError.filename. Check the
    # loader's direct call to read_text so even a module reading its own __file__
    # gets a normal rejection if its code raises an I/O error.
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code is load.fn.__code__:
            return tb.tb_next is not None and tb.tb_next.tb_frame.f_code is Path.read_text.__code__
        tb = tb.tb_next
    return False


class _ModuleSnapshot(NamedTuple):
    """Everything rollback must put back, captured before the first invalidation of a transaction.

    The namespace is a shallow copy: rollback restores bindings (which name refers to which object),
    but not in-place mutations to shared mutable objects. A failed load that appends to a list or
    mutates a dict that was already bound leaves those mutations behind -- rollback only puts the
    name back to the original object reference, it does not rewind what that object contains.
    """

    namespace: dict[str, Any]
    dirty: bool
    doc: Any
    flags: Any


def _snapshot_module_state(module) -> _ModuleSnapshot:
    """Capture pre-transaction state for rollback: namespace shallow copy, `load.dirty`, and the private `__doc__`/`__flags`.

    `module.__dict__` is the reactive namespace, while `__doc__` and the name-mangled `__flags` live in
    the real module dict reached through `object.__getattribute__` -- two different mappings, both of
    which `ReactiveModule.__load` writes on a successful reload.
    """
    real_dict = object.__getattribute__(module, "__dict__")
    load = _load_handle(module)
    return _ModuleSnapshot(dict(module.__dict__), bool(load.dirty), real_dict.get("__doc__"), real_dict.get("_ReactiveModule__flags"))


def _restore_module_state(module, snapshot: _ModuleSnapshot) -> None:
    """Put a module back the way `snapshot` found it, in place.

    The namespace dict is mutated in place rather than replaced: `ReactiveModule` holds it as
    `__namespace`, the proxy holds the same object as its `_data`, and every function `exec` defined
    in an earlier load carries it as `__globals__`. Rebinding it would leave all three pointing at a
    dict the module no longer uses. Writes go through the namespace proxy, not the raw dict, because
    the proxy tracks per-name `Signal`s and a raw `del` leaves a signal claiming a name that is gone.

    `_ReactiveModule__load` is skipped: it is the load handle this very call is invoked from, it is
    stable across reloads, and routing it through the proxy would make the loader a reactive name.
    `__spec__`, `__loader__`, `__name__` and `__file__` need no special casing -- they are in the
    snapshot, unchanged by `exec`, so the identity comparison below leaves them untouched.
    """
    namespace = module.__dict__
    real_dict = object.__getattribute__(module, "__dict__")
    # Deleting a namespace name has no public path: `ReactiveModule` defines no `__delattr__`, so
    # `delattr` reaches `ModuleType.__delattr__`, which looks in the real dict and raises
    # `AttributeError` for a name that only exists in the namespace.
    proxy = module._ReactiveModule__namespace_proxy  # noqa: SLF001
    # A deletion via globals() bypasses the proxy. Restore any missing backing
    # entries before the proxy tries to read or delete them. New names get a
    # placeholder so the loop below retracts their signals too.
    for key in proxy:
        if key not in namespace:
            namespace[key] = snapshot.namespace.get(key)
    for key in [key for key in namespace if key not in snapshot.namespace and key != "_ReactiveModule__load"]:
        # A name the failed load bound that did not exist before it. Which mapping learned about it
        # decides how it comes back out. `__load` runs `exec(code, namespace, proxy)`: module-level
        # statements compile to `STORE_NAME` and write the proxy, keeping the per-name signal in
        # step, but a `global` write inside a function compiles to `STORE_GLOBAL` and writes the raw
        # namespace dict directly, which the proxy never observes.
        signal = proxy._keys.get(key)  # noqa: SLF001 - `.get`, not `[]`: `_keys` is a defaultdict that would mint a signal for a name that has none
        if signal is not None and signal._value:  # noqa: SLF001
            del proxy[key]  # the proxy published this name, so its signal and `_iter` must both learn it is gone
        else:
            # The proxy never published it, so there is nothing reactive to retract: its signal
            # already reads absent and `__iter__` already skips it, which is exactly why
            # `ReactiveMappingProxy.__delitem__` raises `KeyError` for it. Dropping it from the raw
            # dict restores the namespace without inventing a signal transition no subscriber saw.
            del namespace[key]
    for key, value in snapshot.namespace.items():
        if key == "_ReactiveModule__load":
            continue
        signal = proxy._keys.get(key)  # noqa: SLF001 - inspect internal signal state to detect desync
        # Restore if: key missing, identity changed, OR signal is desynced (False/None while key exists).
        # Signal desync can occur if a partial failed load flipped a signal without removing the key.
        if key not in namespace or namespace[key] is not value or (signal is not None and not signal._value):  # noqa: SLF001
            # `setattr`, not a raw dict write: `ReactiveModule.__setattr__` routes an external
            # caller through the proxy, keeping the per-name signal in step.
            # Identity, not equality: a rebound function object is a different object with an equal repr.
            setattr(module, key, value)
    # `__load` sets both of these on a successful reload, so a rolled-back namespace must not keep the
    # new file's values. `__flags` is what `cache_across_reloads` reads to decide annotation handling.
    real_dict["__doc__"] = snapshot.doc
    real_dict["_ReactiveModule__flags"] = snapshot.flags
    # Also set here, not only after the batch flush: the flush is what re-marks this dirty, and a
    # caller that never reaches the flush (an escaping exception) still needs the flag settled.
    _load_handle(module).dirty = snapshot.dirty


def sync_pending(*, force: bool = False) -> dict[str, Any]:
    """Publish queued changes at an actor request boundary. Never invoked by the watcher thread."""
    if not _INSTALLED:
        return {"installed": False, "hmr_available": False, "published": [], "rejected": []}
    # Recovery first, and before the deferral check: a dead watcher queues nothing, so a boundary
    # that skipped this would publish an empty queue and report success while every later source
    # edit went unobserved. `_recover_watcher` is a no-op when the watcher is healthy.
    recovery = _recover_watcher()
    with _STATE_LOCK:
        watcher_failed = _watcher_needs_recovery()
        restarts = _WATCHER_RESTARTS

    def result(*, hmr_available: bool = True, **extra: Any) -> dict[str, Any]:
        """One shape for every return below, so no exit can omit a field a caller reads."""
        return {"installed": True, "hmr_available": hmr_available, "watcher_failed": watcher_failed, "watcher_recovery": recovery, "published": [], "rejected": [], **extra}

    # Recovery budget exhausted: the watcher has died more times than the configured limit allows,
    # proving the cause is still true (an unmounted source root, a missing dependency). This is
    # terminal: the process can no longer observe filesystem changes, so claiming HMR works or
    # attempting to publish queued items would be a lie. Fail closed, leave the queue undrained.
    if _recovery_exhausted(watcher_failed=watcher_failed, restarts=restarts):
        event("publication_refused", reason="watcher_recovery_exhausted", restarts=restarts)
        return result(hmr_available=False)
    if active_scopes():
        event("publication_deferred", reason="active_requests")
        return result(deferred=True)

    from reactivity.hmr.core import HMR_CONTEXT, get_path_module_map
    from reactivity.hmr.hooks import call_post_reload_hooks, call_pre_reload_hooks

    published: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    settled: set[Path] = set()  # decided paths, so an escaping exception knows which items are still owed a decision
    # Modules whose namespace was rolled back, mapped to the `dirty` each must end on. Restoring
    # inside the batch is not enough: writing the old values back through the proxy notifies the
    # reverted names, and the flush on batch exit re-marks their subscribers dirty. A module left
    # dirty re-executes the still-broken file on the next attribute read, which is exactly the
    # half-published state rollback exists to prevent, so the flag is settled again after the flush.
    rolled_back: dict[Any, bool] = {}
    with _SYNC_LOCK:
        with _STATE_LOCK:
            items = list(_PENDING.items())
            _PENDING.clear()
        if not items:
            return result(deferred=False)

        assert _MANIFEST is not None
        path_map = get_path_module_map()
        by_name = {_module_name(module): module for module in path_map.values()}
        revisions: dict[Path, tuple[int, int, int] | None] = {}
        try:
            # Inside the `try`: a raising pre-hook must still run the post-hooks, and must not
            # swallow the items this call already drained out of `_PENDING`.
            call_pre_reload_hooks()
            with HMR_CONTEXT.batch():
                for path, record in items:
                    # A pre-reload hook can rewrite the file on every pass. Preflight already sees that edit.
                    revisions[path] = _revision(path)
                    rel = record["path"]
                    if rel not in _MANIFEST.auto_paths and not force:
                        rejected.append({**record, "error": "not in manifest auto_paths"})
                        settled.add(path)
                        continue
                    if path.suffix == ".py":
                        try:
                            ok, error = syntax_preflight(path)
                        except OSError:
                            continue
                        if not ok:
                            rejected.append({**record, "error": error})
                            settled.add(path)
                            continue
                    module = path_map.get(path.resolve())
                    if module is None:
                        # Every in-scope path is a Python module this process must have imported.
                        # Not being in the map means the live `xinference` came from somewhere else
                        # (a site-packages install while the source root is only a copy), so calling
                        # this "published" would claim a swap that never touched running code. This
                        # is a real hazard here: the sub-pool is started with `-m`, so its cwd wins
                        # `sys.path[0]` while the API process imports from site-packages.
                        rejected.append({**record, "error": "not loaded from this source root: the running process imported this module from elsewhere"})
                        settled.add(path)
                        continue
                    load = _load_handle(module)
                    # Snapshot namespace and private state BEFORE any invalidation, so rollback can restore the pre-transaction state.
                    snapshot = _snapshot_module_state(module)
                    dependents_snapshots: list[tuple[object, _ModuleSnapshot]] = []
                    for name in _MANIFEST.forced_dependents.get(rel, ()):
                        if dependent := by_name.get(name):
                            dependents_snapshots.append((dependent, _snapshot_module_state(dependent)))
                    try:
                        load.invalidate()
                        load()
                        dirty_dependents = sorted(_module_name(candidate) for candidate in path_map.values() if getattr(_load_handle(candidate), "dirty", False))
                        forced_dependents_reexecuted = []
                        for name in _MANIFEST.forced_dependents.get(rel, ()):
                            dependent = by_name.get(name)
                            if dependent is None:
                                raise RuntimeError(f"forced dependent {name!r} is not loaded")
                            dependent_load = _load_handle(dependent)
                            dependent_load.invalidate()
                            dependent_load()
                            forced_dependents_reexecuted.append(name)
                        published.append({**record, "mode": "eager", "dirty_dependents": dirty_dependents, "forced_dependents_reexecuted": forced_dependents_reexecuted})
                        settled.add(path)
                        # This item re-executed these modules successfully, so an earlier item's rollback
                        # of them no longer describes their state and must not be re-applied after the flush.
                        rolled_back.pop(module, None)
                        for name in forced_dependents_reexecuted:
                            if (reexecuted := by_name.get(name)) is not None:
                                rolled_back.pop(reexecuted, None)
                    except BaseException as exc:
                        # Target or forced dependent load failed: rollback all affected modules to their pre-transaction state.
                        _restore_module_state(module, snapshot)
                        rolled_back[module] = snapshot.dirty
                        for dependent, dep_snapshot in dependents_snapshots:
                            _restore_module_state(dependent, dep_snapshot)
                            rolled_back[dependent] = dep_snapshot.dirty
                        if not isinstance(exc, Exception):
                            raise
                        if isinstance(exc, OSError) and _is_source_read_error(exc, load):
                            continue
                        rejected.append({**record, "error": f"{type(exc).__name__}: {exc}"})
                        settled.add(path)
        finally:
            # The batch flush re-marks subscribers of reverted names dirty. A module rolled back to
            # a good state but left dirty will re-execute the still-broken file on the next attribute
            # read, which is the half-published namespace rollback prevents, so settle the flag again.
            for module_obj, snapshot_dirty in rolled_back.items():
                _load_handle(module_obj).dirty = snapshot_dirty
            # Preflight and reload read independently. A save during either needs another pass,
            # even if it reverts before the watcher debounces or the candidate was rejected.
            with _STATE_LOCK:
                for path, record in items:
                    if path in _PENDING:
                        continue
                    if path not in settled:
                        # A failed pre-hook or source read won't trigger another watcher event.
                        _PENDING[path] = record
                        continue
                    try:
                        digest = sha256(path)
                    except ScopeError:
                        _FILE_DIGESTS.pop(record["path"], None)
                        continue
                    if _revision(path) != revisions[path]:
                        _PENDING[path] = record
                    else:
                        _FILE_DIGESTS[record["path"]] = digest
            call_post_reload_hooks()

    for item in published:
        event("published", **item)
    for item in rejected:
        event("rejected", **item)
    return result(deferred=len(settled) < len(items), published=published, rejected=rejected)


def manifest_source_root() -> Path | None:
    """The root this process is actually watching, or `None` when HMR was never installed here."""
    manifest = _MANIFEST
    return None if manifest is None else manifest.source_root


def state() -> dict[str, Any]:
    with _STATE_LOCK:
        pending = list(_PENDING.values())
        watcher_failed = _watcher_needs_recovery()
        restarts = _WATCHER_RESTARTS
    thread = _WATCH_THREAD
    from .telemetry import snapshot

    return {
        "installed": _INSTALLED,
        "watcher_failed": watcher_failed,
        "watcher_alive": bool(thread is not None and thread.is_alive()),
        "watcher_restarts": restarts,
        "watcher_recovery_exhausted": _recovery_exhausted(watcher_failed=watcher_failed, restarts=restarts),
        "pending": pending,
        "manifest": _MANIFEST.as_dict() if _MANIFEST else None,
        "telemetry": snapshot(),
    }

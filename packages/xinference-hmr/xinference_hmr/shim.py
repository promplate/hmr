"""Importable, testable half of the `sitecustomize` shim used by `xinference-hmr`."""

from __future__ import annotations

import os
import sys
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

SKIP_MARKER = "HMR_XINFERENCE_SKIP"  # set by a process that must not inherit injection


def parse_runtime(spec: str) -> tuple[str, str]:
    """Parse `module:callable`. Raising here is deliberate: a typo must not silently disable HMR."""
    module, sep, attribute = spec.partition(":")
    if not sep or not module or not attribute:
        raise ValueError(f"HMR_XINFERENCE_RUNTIME must be 'module:callable', got {spec!r}")
    return module, attribute


def should_install(env: dict[str, str]) -> bool:
    return env.get("HMR_XINFERENCE_ENABLE") == "1" and not env.get(SKIP_MARKER) and bool(env.get("HMR_XINFERENCE_RUNTIME"))


def load_runtime(spec: str):
    module, attribute = parse_runtime(spec)
    target = getattr(import_module(module), attribute)
    if not callable(target):
        raise ValueError(f"HMR_XINFERENCE_RUNTIME {spec!r} resolves to {type(target).__name__}, which is not callable")
    return target


def check_runtime(spec: str) -> None:
    """Resolve the spec for real, so the wrapper can reject it before `execve`.

    `site` reports a failing `sitecustomize` as one line on stderr and carries on, which
    inside Xinference's startup output reads as "HMR silently did nothing". Same resolution
    as `load_runtime`, minus the call.
    """
    try:
        load_runtime(spec)
    except ValueError:
        raise
    except Exception as exc:  # an ImportError from the runtime's own imports is equally fatal, and equally invisible later
        raise ValueError(f"HMR_XINFERENCE_RUNTIME {spec!r} could not be loaded: {type(exc).__name__}: {exc}") from exc


def install_from_env(env: dict[str, str] | None = None) -> object | None:
    """Invoke the configured runtime entrypoint, or do nothing when not enabled."""
    env = dict(os.environ) if env is None else env
    if not should_install(env):
        return None
    return load_runtime(env["HMR_XINFERENCE_RUNTIME"])()


def next_sitecustomize(shim_file: str, path: list[str] | None = None) -> Path | None:
    """Find the `sitecustomize` this shim shadowed, if the environment had one."""
    shim_dir = Path(shim_file).resolve().parent
    for entry in sys.path if path is None else path:
        if not entry:
            continue
        candidate = Path(entry).resolve()
        if candidate == shim_dir:
            continue
        for target in (candidate / "sitecustomize" / "__init__.py", candidate / "sitecustomize.py"):
            if target.is_file():
                return target
    return None


def chain_to_next_sitecustomize(shim_file: str) -> Path | None:
    """Execute the shadowed `sitecustomize` in its own namespace before we install."""
    target = next_sitecustomize(shim_file)
    if target is None:
        return None
    spec = spec_from_file_location("sitecustomize", target)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load sitecustomize from {target}")
    # Relative imports in a sitecustomize package need its real parent module.
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return target

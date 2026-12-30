"""Importable, testable half of the `sitecustomize` shim used by `sglang-hmr`."""

from __future__ import annotations

import os
import sys
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

SKIP_MARKER = "HMR_SGLANG_SKIP"


def parse_runtime(spec: str) -> tuple[str, str]:
    """Parse `module:callable`. Raising here is deliberate: a typo must not silently disable HMR."""
    module, sep, attribute = spec.partition(":")
    if not sep or not module or not attribute:
        raise ValueError(f"HMR_SGLANG_RUNTIME must be 'module:callable', got {spec!r}")
    return module, attribute


def should_install(env: dict[str, str]) -> bool:
    return env.get("HMR_SGLANG_ENABLE") == "1" and not env.get(SKIP_MARKER) and bool(env.get("HMR_SGLANG_RUNTIME"))


def load_runtime(spec: str):
    module, attribute = parse_runtime(spec)
    target = getattr(import_module(module), attribute)
    if not callable(target):
        raise TypeError(f"HMR_SGLANG_RUNTIME {spec!r} resolves to {type(target).__name__}, which is not callable")
    return target


def check_runtime(spec: str) -> None:
    """Resolve the spec for real, so the wrapper can reject it before `execve`."""
    try:
        load_runtime(spec)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"HMR_SGLANG_RUNTIME {spec!r} could not be loaded: {type(exc).__name__}: {exc}") from exc


def install_from_env(env: dict[str, str] | None = None) -> object | None:
    """Invoke the configured runtime entrypoint, or do nothing when not enabled."""
    env = dict(os.environ) if env is None else env
    if not should_install(env):
        return None
    return load_runtime(env["HMR_SGLANG_RUNTIME"])()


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
    if target.name == "__init__.py":
        # The package may import sitecustomize.submodule, including after this shim returns.
        name = "sitecustomize"
        spec = spec_from_file_location(name, target, submodule_search_locations=[str(target.parent)])
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load chained sitecustomize package {target}")
        module = module_from_spec(spec)
        previous = sys.modules.get(name)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
            raise
    else:
        code = compile(target.read_bytes(), str(target), "exec", dont_inherit=True)
        exec(code, {"__file__": str(target), "__name__": "sitecustomize"})
    return target

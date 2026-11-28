# uvicorn-hmr

[![PyPI - Version](https://img.shields.io/pypi/v/uvicorn-hmr)](https://pypi.org/project/uvicorn-hmr/)
[![PyPI - Downloads](https://img.shields.io/pypi/dw/uvicorn-hmr)](https://pepy.tech/projects/uvicorn-hmr)

This package provides hot module reloading (HMR) for [`uvicorn`](https://github.com/encode/uvicorn).

It uses [`watchfiles`](https://github.com/samuelcolvin/watchfiles) to detect FS modifications,
re-executes the corresponding modules with [`hmr`](https://github.com/promplate/pyth-on-line/tree/main/packages/hmr) and, by default, restarts the server in the same process.
The experimental `--generations` option keeps the server and its sockets alive while replacing the application and draining old requests.

**HOT** means the main process never restarts, and reloads are fine-grained (only the changed modules and their dependent modules are reloaded).
Since the python module reloading is on-demand and the server is not restarted on every save, it is much faster than the built-in `--reload` option provided by `uvicorn`.

## Why?

1. When you use [`uvicorn --reload`](https://uvicorn.dev/settings/?h=reload#development), it restarts the whole process on every file change, but restarting the whole process is unnecessary:
   - There is no need to restart the Python interpreter, neither all the 3rd-party packages you imported.
   - Your changes usually affect only one single file, the rest of your application remains unchanged.
2. [`hmr`](https://pyth-on-line.promplate.dev/hmr) tracks dependencies at runtime, remembers the relationships between your modules and only reruns necessary modules.
3. Since [v0.7](https://github.com/promplate/pyth-on-line/releases/tag/hmr/v0.7.0), `hmr` also tracks file system access - any file your code reads (config files, templates, data files, etc.) becomes reactive and will trigger reloads when modified.
4. So you can save a lot of time by not restarting the whole process on every file change. You can see a significant speedup for debugging large applications.
5. Although magic is involved, we thought and tested them very carefully, so everything works just as-wished.
   - Your lazy loading through module-level `__getattr__` still works
   - Your runtime imports through `importlib.import_module` or even `__import__` still work
   - Even valid circular imports between `__init__.py` and sibling modules still work
   - Fine-grained dependency tracking in the above cases still work
   - Decorators still work, even meta programming hacks like `getsource` calls work too
   - Standard dunder metadata like `__name__`, `__doc__`, `__file__`, `__package__` are correctly set
   - ASGI lifecycles are preserved
6. We did some elegant engineering to optimize UX and performance of `uvicorn`:
   - In the default mode, the reloader and the server stay in the same thread, so we can gracefully wait for the server to shutdown before reloading.
   - `uvicorn`'s main loop has a 100ms tick interval, we optimized it into an event-driven model, so the server can respond to shutdown calls instantly!

Normally, you can replace `uvicorn --reload` with `uvicorn-hmr` and everything will work as expected, with a much faster refresh experience.

## Installation

```sh
pip install uvicorn-hmr
```

<details>

<summary> Or with extra dependencies: </summary>

```sh
pip install uvicorn-hmr[all]
```

This will also install [`fastapi-reloader`](../fastapi-reloader/), enabling the `--refresh` flag for automatic browser page refresh.

> ### About the auto refresher
>
> The `--refresh` flag enables automatic HTML page refresh via the `fastapi-reloader` package. This differs from Uvicorn's built-in `--reload` functionality (see configuration section for details).
>
> Server reloading is a core feature of `uvicorn-hmr` and is always active, regardless of the `--refresh` flag. The `--refresh` flag specifically controls HTML page auto-refresh, a feature not available in standard Uvicorn.
>
> If you don't need HTML page auto-refresh, simply omit the `--refresh` flag. If you do, ensure `fastapi-reloader` is installed via `pip install fastapi-reloader` or `pip install uvicorn-hmr[all]`.

</details>

## Usage

Replace

```sh
uvicorn main:app --reload
```

with

```sh
uvicorn-hmr main:app
```

Everything will work as-expected, but with **hot** module reloading.

## Experimental application generations

The prototype requires the companion HMR core change, which is pinned in this
repository's `tool.uv.sources` for development and CI. Until that API is released,
install that exact source revision when testing with pip:

```sh
pip install "hmr @ git+https://github.com/promplate/pyth-on-line@dca5fabc89ccab6c465f4c3e89e5913170dc0984#subdirectory=packages/hmr"
pip install -e packages/uvicorn-hmr
```

From a checkout of this repository, `uv sync --all-packages` selects the pinned
core automatically. The existing PyPI dependency range is unchanged; release the
core and raise this adapter's minimum HMR version before publishing this feature.

```sh
uvicorn-hmr main:app --generations
```

Uvicorn receives one stable [`GenerationApp`](https://github.com/promplate/pyth-on-line/blob/dca5fabc89ccab6c465f4c3e89e5913170dc0984/packages/hmr/ASGI.md) from the HMR core.
Each HTTP request or WebSocket connection captures the current application. On a reload, the wrapper starts the candidate's lifespan while existing traffic continues, then publishes it only after `lifespan.startup.complete`.
New requests, including requests on an existing HTTP keep-alive connection, use the new generation. Already running WebSockets and SSE responses retain their application until they finish.
The old generation's lifespan shuts down after all its ASGI calls return, including their cleanup. If they outlive `--drain-timeout`, the wrapper closes old WebSockets with code `1012` and cancels the remaining scopes; an unfinished HTTP/SSE response is aborted.

Candidate startup failure, exception, early return or timeout leaves the previous generation serving. Fixing the file triggers another attempt.
Filesystem changes arriving during startup are buffered, and candidate startup/publication is serialized.

`--generations` currently rejects `--refresh` and its deprecated `--reload` alias because `fastapi-reloader` does not preserve lifespan state.
Browser auto-refresh remains available in the default server restart mode.

This mode is opt-in because generation lifespans overlap. Existing applications that start process-wide resources in their normal lifespan must split those resources out before enabling it.
Without `--generations`, the existing server restart behavior is preserved.

### Shared and generation lifespans

```sh
uvicorn-hmr main:app --generations --lifespan-shared resources:shared
```

`--lifespan-shared` names a separate ASGI3 callable, resolved once on initial load. It receives only lifespan events and starts before the first generation.
The normal `main:app` lifespan runs for every generation, so both layers can be active together. Final shutdown drains generations before closing the shared lifespan.
Use the shared layer for pools, process-wide samplers and watchers; use the generation layer for resources that can safely overlap.

For example, with FastAPI, `resources.py` can own shared state:

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI

@asynccontextmanager
async def shared_lifespan(app):
    # Open shared pools/watchers here, and close them after the yield.
    yield {"shared_cache": {}}

shared = FastAPI(lifespan=shared_lifespan)
```

And `main.py` can construct each generation:

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request

VERSION = "one"

def make_app(version):
    @asynccontextmanager
    async def lifespan(app):
        yield {"generation_cache": {}}

    app = FastAPI(lifespan=lifespan)

    @app.get("/")
    async def index(request: Request):
        return {"version": version, "shared_cache": request.state.shared_cache}

    return app

app = make_app(VERSION)
```

Every generation receives a shallow copy of shared lifespan state, then adds its own state. Every request receives another shallow copy of that generation's state.
Nested resource objects are shared by reference; later top-level assignments in shared state do not rewrite already running generations' dictionaries. Use distinct keys for shared and generation resources.
Lifespan tasks and request tasks do not share `ContextVar` assignments: pass resources through `scope["state"]` or explicit closures instead.

Lifespan support is strict in this mode. A bare ASGI app without lifespan handling must opt out with `--generation-lifespan off`; the separate shared lifespan, if provided, still runs.

| Option | Default | Meaning |
| --- | --- | --- |
| `--generations` | off | Replace applications without restarting Uvicorn |
| `--lifespan-shared module:attribute` | none | A separate ASGI lifespan, started once |
| `--generation-lifespan on/off` | `on` | Require per-generation startup/shutdown acknowledgements |
| `--startup-timeout` | 10 seconds | Deadline for each shared or generation startup |
| `--shutdown-timeout` | 10 seconds | Deadline for lifespan shutdown and cancellation cleanup |
| `--drain-timeout` | 30 seconds | Grace period for old requests/connections |

The timeout options apply only to generation mode and must be positive finite numbers.

### Isolation boundary

Generations preserve application references, active coroutine code and captured local/closure values. They do **not** snapshot Python modules:

- HMR re-executes modules in their existing globals dictionaries. An old handler's next global lookup, imported module access or monkey-patched library call can observe the new version. The factory above deliberately captures `version` in a closure.
- Re-executed installers must be idempotent. New class definitions create new class objects; old instances keep their old class.
- A failed candidate rolls back application dispatch, not module execution, global mutations or external effects.
- Module `on_dispose` hooks still run when modules reload, before generations drain. Keep generation-owned resource cleanup in its lifespan, not in a module dispose hook.
- Detached background tasks are not counted as active request scopes. Own and stop them from the appropriate lifespan.

This prototype uses one asyncio event loop. Blocking startup code blocks that loop, and code that suppresses cancellation cannot be forcibly stopped inside the process; resources remain live while such scopes finish.
Dependencies/runtime changes and process crashes remain outside this mechanism. Changing a shared lifespan requires restarting the server.

## CLI Arguments

I haven't copied all the configurable options from `uvicorn`. But contributions are welcome!

For now, `host`, `port`, `log-level`, `env-file` are supported and have exactly the same semantics and types as in `uvicorn`.

The behavior of `reload_include` and `reload_exclude` is different from uvicorn in several ways:

1. Uvicorn allows specifying patterns (such as `*.py`), but in uvicorn-hmr only file or directory paths are allowed; patterns will be treated as literal paths.
2. Uvicorn supports watching non-Python files (such as templates), and uvicorn-hmr also supports hot-reloading when any accessed files are modified (including config files, templates, data files, etc.) through reactive file system tracking.
3. Uvicorn always includes/excludes all Python files by default (even if you specify `reload-include` or `reload-exclude`, all Python files are still watched/excluded accordingly), but uvicorn-hmr only includes/excludes the paths you specify. If you do not provide `reload_include`, the current directory is included by default; if you do provide it, only the specified paths are included. The same applies to `reload_exclude`.

The following options are supported but do not have any alternative in `uvicorn`:

- `--refresh`: Enables auto-refreshing of HTML pages in the browser whenever the server restarts. Useful for demo purposes and visual debugging. This is **totally different** from `uvicorn`'s built-in `--reload` option, which is always enabled and can't be disabled in `uvicorn-hmr` because hot-reloading is the core feature of this package.
- `--clear`: Wipes the terminal before each reload. Just like `vite` does by default.

The two features above are opinionated and are disabled by default. They are just my personal practices. If you find them useful or want to suggest some other features, feel free to open an issue.

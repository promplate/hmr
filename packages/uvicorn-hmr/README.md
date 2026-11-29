# uvicorn-hmr

[![PyPI - Version](https://img.shields.io/pypi/v/uvicorn-hmr)](https://pypi.org/project/uvicorn-hmr/)
[![PyPI - Downloads](https://img.shields.io/pypi/dw/uvicorn-hmr)](https://pepy.tech/projects/uvicorn-hmr)

This package provides hot module reloading (HMR) for [`uvicorn`](https://github.com/encode/uvicorn).

It uses [`watchfiles`](https://github.com/samuelcolvin/watchfiles) to detect FS modifications,
re-executes the corresponding modules with [`hmr`](https://github.com/promplate/pyth-on-line/tree/main/packages/hmr) and restart the server (in the same process).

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
   - Since the reloader and the server stay in the same thread, we can gracefully wait for the server to shutdown before reloading, which avoids long weird tracebacks that you will see when you keep pressing save during `uvicorn --reload`.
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

```sh
uvicorn-hmr main:app --generations --drain-timeout 30
```

This opt-in mode uses [`asgi-hmr`](../asgi-hmr/) to keep the Uvicorn server and
listener alive. A candidate must finish lifespan startup before new scopes use
it. Existing WebSockets and SSE responses retain their original app and resources;
retired generations shut down independently after their calls return. A failed
candidate leaves the previous app selected.

If the app requires old cleanup to finish before new startup, opt out of lifespan
overlap while keeping generation mode and the same server/listener:

```sh
uvicorn-hmr main:app --generations --no-lifespan-overlap
```

The wrapper stops dispatching new calls, drains old WS/SSE/HTTP scopes, completes
the old generation's lifespan cleanup, then starts the candidate. New HTTP
requests receive 503 and new WebSockets are rejected before acceptance during
this interval. Long-lived scopes use the configured drain deadline. There is no
rollback to an already closed generation: if startup fails, requests remain
unavailable until a later source change starts a valid candidate. Failed cleanup
requires a wrapper restart. Shared lifespan remains active across replacements.

This flag controls ASGI lifespan ordering only. Python module reload and
`on_dispose` still run before the wrapper receives the candidate; import-time
side effects are outside this guarantee. `--lifespan-overlap` is the default
within `--generations`; `--no-lifespan-overlap` requires `--generations`.

The app's ordinary lifespan runs per generation. Use
`--lifespan-shared resources:lifespan` for a separate ASGI lifespan callable that
runs once per wrapper/event loop. Move pools, samplers or watchers that must
not overlap into this explicit shared lifecycle. State is shallow-copied from
shared lifespan to generation lifespan, then to each request.

`--startup-timeout`, `--shutdown-timeout` and `--drain-timeout` default to 30
seconds. At the drain deadline, the wrapper attempts a 1012 WebSocket close and
cancels unfinished HTTP streams. The deadline also bounds the server's final
graceful request wait, rounded up to whole seconds. At shutdown, the adapter
closes reload admission before waiting for connections and requests cancellation
only once per unfinished task, allowing its cleanup to finish before lifespan
shutdown. Cancellation must be cooperative; this is not a hard process-exit
deadline. `--refresh` still explicitly asks browser clients to refresh after a
successful swap.

If a generation's lifespan exits unexpectedly, new requests are rejected until
a healthy candidate replaces it. A shared lifespan failure requires restarting
the wrapper/process. If Uvicorn returns after successful initial startup without
delivering lifespan shutdown, the adapter still performs ordered cleanup.
After failed initial startup, it likewise keeps the event loop alive for any
retained rollback tasks, so shared resources close after generation cleanup.

This is an asyncio/ASGI3 prototype requiring lifespan support. It preserves
connection and resource ownership, not module snapshots: old functions can
read new globals, new monkey patches and shared mutable values. `on_dispose`
runs before old scopes drain, so generation resources must be closed in their
lifespan. Read the [full lifecycle and isolation contract](../asgi-hmr/) before
enabling overlap in an existing application.

Both packages live in this repository and use the published `hmr` dependency:

```sh
uv sync --all-packages
uv run python -m unittest discover -s tests -v
```

The same tests run in the existing CI matrix and cover real TCP WebSocket/SSE
connections, actual source edits, startup rollback, multiple retiring generations,
drain deadlines, changes during startup and final process shutdown.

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

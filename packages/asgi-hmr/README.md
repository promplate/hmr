# asgi-hmr

Experimental ASGI3 application generations for asyncio. The protocol server
holds one `HotReload` wrapper for its lifetime. By default, a reload starts a
candidate's lifespan, selects it for new scopes, and drains the previous
generation without restarting the server or its listener.

```python
from asgi_hmr import HotReload

wrapper = HotReload(
    first_app,
    lifespan_shared=shared_lifespan_app,  # optional ASGI3 lifespan callable
    startup_timeout=30,
    shutdown_timeout=30,
    drain_timeout=30,
)

# Give wrapper to an ASGI server with lifespan enabled. After startup:
generation = await wrapper.reload(next_app)
```

This package owns ASGI dispatch, lifespan and drain semantics. Server adapters
such as [`uvicorn-hmr`](../uvicorn-hmr/) own server configuration and file
watching. It depends on the released `hmr` reactivity package, with no changes
to its module loader and no Uvicorn, Starlette or FastAPI dependency.

## Scope ownership and rollback

Each HTTP request or WebSocket selects the current generation and registers
its scope before the first `await`. The count is released in `finally` after
the full application call returns, including cleanup or background work awaited
by that call. SSE is a long-lived HTTP scope; the next HTTP keepalive request
selects the current generation again. Detached background tasks must be managed
by the application's lifespan; they are not counted as request scopes.

By default, `reload(app)` serializes candidates, awaits `lifespan.startup.complete`,
then atomically swaps `current`. The old generation drains independently. Exceptions,
`startup.failed`, startup timeout and caller cancellation keep the previous app
selected and request candidate cleanup. Initial startup failure is reported to
the server. Applications must implement ASGI3 lifespan; an arbitrary startup
exception is never treated as "lifespan unsupported".

`wrapper.current` and `wrapper.retired` expose generation objects with `number`,
`app`, `state`, `active`, `closed` and `error`. The `closed` event is set only
when all calls have returned and the lifespan task has ended. Shutdown errors
remain visible through `error`.

`current` is `None` while a reload without lifespan overlap has no available
generation. The next successful reload restores it.

If a lifespan exits unexpectedly after startup, the wrapper rejects new HTTP
requests with 503 and new WebSockets before acceptance instead of invoking an
app with ended resources. If the app sends `lifespan.shutdown.complete` or
`lifespan.shutdown.failed` before the wrapper requests shutdown, rejection
starts immediately, even while middleware finishes cleanup.
A generation failure affects that generation. A healthy candidate can replace
it. A shared lifespan failure blocks every generation and further reloads,
requiring a wrapper/process restart. Failure of an already retired generation
does not stop a healthy current generation.
Existing calls can still fail if the application has already closed resources
underneath them; the wrapper cannot restore those resources.

At the drain deadline, the wrapper attempts to close accepted WebSockets with
code **1012** and cancels remaining calls. A stalled send or disconnected peer
can prevent delivery of the close frame. If a data send stalls before the
forced close can start, the cancelled handler can still send its own close
frame. If cancellation interrupts a close inside send middleware, the wrapper
rejects a retry.
A close before acceptance follows ASGI's HTTP 403 rejection semantics. The
wrapper serializes sends and forwards response bodies without buffering. If
cancellation interrupts an SSE response, Uvicorn closes the connection. For a
chunked HTTP/1.1 response, the missing final chunk tells the client the stream
ended early. For a close-delimited response, such as HTTP/1.0 without
`Content-Length`, the same EOF also signals normal completion.

Cancellation is cooperative. Tasks which ignore it retain their generation
resources until they actually return, with a diagnostic. Synchronous blocking
code can stall the event loop and its timers. A process restart is still needed
for hard cancellation. This prototype supports asyncio, including AnyIO on
asyncio; it does not implement a Trio backend or ASGI2/WSGI adaptation.

`shutdown_timeout` gives the shutdown handshake and the lifespan task's return
one combined deadline. On expiry, the wrapper requests cancellation and allows
another `shutdown_timeout` for cancellation cleanup. If the task still has not
returned, resource retention continues; this setting is not a hard limit on
total shutdown time. Initial startup failure is reported after a bounded
cancellation grace even if a task is still retained. Its ongoing cleanup can
outlive the failure notification. Shared resources stay alive until that task
actually exits, provided the host keeps the event loop running. The Uvicorn
adapter awaits this cleanup before leaving its loop, including failed startup.

Server adapters can call synchronous `wrapper.stop_accepting()` before waiting
for connections, preventing new scopes and in-flight reload commits. At the
drain deadline, call `wrapper.expire_http_calls()` before cancelling requests
so their handlers cannot send a final body on an interrupted stream. The normal
ASGI shutdown message then performs ordered cleanup. `await wrapper.shutdown()`
provides the same idempotent cleanup when a server returns without delivering
that message; repeated calls share one shutdown task.

## Disabling lifespan overlap

Overlapping lifespans require that a candidate can start while the previous
generation still owns its resources, and that the previous generation's cleanup
cannot undo the candidate's setup. This is an application contract, not a
guarantee that ASGI provides for arbitrary startup and cleanup hooks.

Opt out for generation resources that must be released before replacement:

```python
wrapper = HotReload(first_app, lifespan_overlap=False)
```

| Behavior | `lifespan_overlap=True` (default) | `lifespan_overlap=False` |
| --- | --- | --- |
| Candidate startup | Before the previous generation drains | After previous calls and lifespan cleanup finish |
| New HTTP requests during replacement | Served by the previous generation until the swap | HTTP 503 until the candidate is ready |
| Existing WS/SSE calls | Remain on their generation while the candidate serves | Drain first; overdue calls are cancelled before candidate startup |
| Candidate startup failure | Previous generation stays selected | No active generation; a later reload can recover |
| Server and listener | Retained | Retained |

The serial path first stops selecting the previous generation for new calls,
then applies the normal drain and cleanup policy. It waits for the lifespan task
to return, not just its shutdown acknowledgement. New WebSockets are rejected
before acceptance during the gap; new requests are not queued. `lifespan_shared`
stays running across successful replacements and startup retries.

Once the old generation has shut down, it cannot serve as a rollback target.
After candidate startup failure or caller cancellation, a later `reload()` waits
for any retained cleanup before starting another candidate. A cleanup error
blocks further startup until the wrapper is restarted: the wrapper cannot assume
that exclusive resources were released successfully. Cancellation-resistant
cleanup can therefore delay a serial reload indefinitely.

Trigger serial reloads from an external control task. A counted request must
not await its own replacement, including indirectly through a child task, because
replacement waits for that request to finish. A direct in-scope `reload()` is
rejected before changing the selected generation.

This option orders **ASGI lifespans**. It does not defer Python module execution,
imports, monkey patches or `on_dispose` until old scopes drain. Resources created
at import time or released by module disposal still need explicit ownership;
the module isolation limits below apply in both modes.

## Shared and per-generation lifespans

The app's ordinary lifespan runs for every generation. The optional
`lifespan_shared` is a separate ASGI lifespan callable: it starts once per
wrapper/event loop, before the first generation, and exits after all generations.
Each worker owns its own wrapper and shared resources.

Applications must explicitly separate work that can overlap from resources
that must exist only once. Shared pools, samplers and config watchers belong
in `lifespan_shared`; generation-local caches and managed background work
belong in the ordinary app lifespan. The wrapper cannot infer this separation
from an existing FastAPI lifespan.

```python
async def shared_lifespan(scope, receive, send):
    message = await receive()
    assert message["type"] == "lifespan.startup"
    async with open_database_pool() as pool:
        scope["state"]["database"] = pool
        await send({"type": "lifespan.startup.complete"})
        message = await receive()
        assert message["type"] == "lifespan.shutdown"
    await send({"type": "lifespan.shutdown.complete"})
```

Each generation receives a shallow copy of shared state; each request receives
a shallow copy of its generation's state. Top-level dictionary changes are
local, while objects inside it remain shared by reference. Use distinct keys
for shared and generation resources. Keep cleanup references in lifespan-local
variables so module-global rebinding cannot redirect cleanup to a newer pool.

Every full lifespan executes in one stable task, allowing AnyIO task groups and
cancel scopes to span startup through shutdown. Owned background tasks reset
inherited HMR dependency tracking while preserving other user ContextVars.
Lifespan reactive reads therefore cannot subscribe the initiating reload
computation. Use state for resource transfer: ContextVar changes made inside
shared lifespan are not propagated into sibling request or generation tasks.

By default, lifespan and drain tasks copy their caller's ContextVars. If a
request handler calls `reload()`, its tenant, principal or tracing bindings
also reach the candidate's lifespan. To run lifecycle tasks in a trusted
application context, supply `lifespan_context` when constructing the wrapper.

```python
from contextvars import Context, copy_context

# Capture application bindings before entering any request context.
wrapper = HotReload(first_app, lifespan_context=copy_context())

# Or start lifecycle tasks with ContextVar defaults only.
neutral_wrapper = HotReload(first_app, lifespan_context=Context())
```

The wrapper snapshots the supplied context and copies it for each lifespan
and drain task. Request handlers keep the context supplied by the server.
When a drain closes a WebSocket, send middleware runs in a copy of that
connection task's context. Context copies preserve references to mutable
values. Changes to shared objects and process-wide state remain visible
across tasks.

## Actual isolation boundary

Generations retain app/coroutine identity and resource ownership. They do not
snapshot Python modules. The HMR loader reuses each module's globals dictionary:

| Old scope's reference | After reload |
| --- | --- |
| App object, running coroutine/code object | Retained |
| Immutable value captured in a local, default or closure | Retained |
| Directly held class/instance | Retained; a redefined class is a different object |
| Module-global variable, helper name, or fresh runtime import | May resolve a new binding |
| Captured helper function | Same function object, but its global reads can change |
| Shared mutable object or library monkey patch | Changes visible across generations |

`on_dispose` runs when the module re-executes, **before old scopes drain**.
Generation-owned resources must be closed by their lifespan, not by
`on_dispose`. Module-level installers must remain idempotent. Failed candidate
startup cannot undo changed globals, monkey patches, threads or external writes.
Rollback guarantees dispatch and lifecycle ownership, not module transactions.
Dependency/runtime changes and crash isolation still require a new process.

The shared callable's identity is selected at wrapper startup, but its globals
are not frozen either. Keep shared setup outside the reload path where possible;
replacing shared resources requires restarting the wrapper/process.

## Verification

From this repository, `uv sync --all-packages` installs this package and its
adapter together. Run `uv run python -m unittest discover -s tests -v` for real
TCP WebSocket/SSE tests, actual watcher/source edits, lifecycle failures and
drain deadlines. The fixtures explicitly demonstrate old captured values
coexisting with new module globals and monkey patches.

- [ASGI lifespan/state](https://asgi.readthedocs.io/en/stable/specs/lifespan.html)
- [HTTP/WebSocket scopes, flushing and close semantics](https://asgi.readthedocs.io/en/stable/specs/www.html)
- [AnyIO cancellation and task-local scope ordering](https://anyio.readthedocs.io/en/stable/cancellation.html)

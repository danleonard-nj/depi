# Disposal

Disposal is `depi` calling a cleanup method on the instances it created, when
their lifetime ends. Scoped instances are disposed when their **scope** ends;
singletons are disposed when the **provider** is disposed.

## The cleanup hook convention

`depi` has no disposable interface. It looks for a method by name and calls
**exactly one** per instance, the first it finds:

1. `dispose()`
2. `aclose()`
3. `close()`

So `httpx.Client` (`close`), `httpx.AsyncClient` (`aclose`) and
`aiohttp.ClientSession` (`async def close`) are released without wrapping.
The convention is implicit: any scoped or singleton instance with a `close()` gets
it called at teardown, even if `close()` means something else to that class. Give
such a class a `dispose()` to take control of what happens.

`__aexit__` / `__exit__` are **not** cleanup hooks. `depi` never enters an
instance's context, so it never exits one. An instance with `__aexit__` but none
of the three hooks is left open and a warning is logged.

## Synchronous and asynchronous disposal

Both the scope and the provider offer two ways to dispose:

| | Scope | Provider |
| --- | --- | --- |
| synchronous | `scope.dispose()`, `with` exit | `provider.dispose()`, `with` exit |
| asynchronous | `await scope.aclose()`, `async with` exit | `await provider.aclose()`, `async with` exit |

- **Asynchronous disposal** calls each hook and awaits the result when it is
  awaitable, so sync and async hooks both work.
- **Synchronous disposal cannot release async resources.** A hook that is an
  `async def` is not called, and a coroutine returned by any other hook is closed
  unawaited; either way that resource **stays open** and a warning is logged.
  Choose `aclose()` / `async with` whenever an instance may need async cleanup.
  `depi` never starts an event loop or cancels a returned task or future.

Instances are disposed in **reverse construction order**, whatever kind of hook
each one has, so a service is torn down before the services it depends on. Each
object is disposed **once**, even if several registrations resolve to it.
A failing hook — sync or async — is logged and the rest are still disposed;
do not rely on the exception propagating. (A cancellation of the disposing task
does propagate and stops disposal there.)

After disposal the scope or provider is sealed: resolving from it, creating a
scope from a disposed provider, or resolving from a live scope whose provider was
disposed raises [`ContainerDisposedError`][depi.ContainerDisposedError]. Disposing
again does nothing.

```python
class UnitOfWork:
    def __init__(self, pool: ConnectionPool):
        self._conn = pool.acquire()

    def dispose(self) -> None:
        self._conn.release()

services.add_scoped(UnitOfWork)

with provider.create_scope() as scope:
    scope.resolve(UnitOfWork)
# UnitOfWork.dispose() called here
```

For an async resource:

```python
class DbSession:
    async def aclose(self) -> None:
        await self._session.close()

services.add_scoped(DbSession)

async with provider.create_scope() as scope:
    await scope.resolve_async(DbSession)
# DbSession.aclose() awaited here
```

## Singletons: disposing the provider

The provider owns the singletons it constructed, whether built eagerly by
`build()` / `build_async()` or lazily on first resolve. Each provider owns its
own: two providers built from one `ServiceCollection` never share a constructed
singleton.

```python
async def make_client(_) -> httpx.AsyncClient:
    return httpx.AsyncClient()

services.add_singleton(httpx.AsyncClient, factory=make_client)

async with ServiceProvider(services) as provider:
    await provider.build_async()
    ...  # run the application
# AsyncClient.aclose() awaited here, closing its connections
```

Disposing the provider does not dispose scopes created from it; dispose those
first. Their own instances stay theirs, but they can no longer resolve.

## Ownership

Disposal is by ownership, not reference tracking:

- **A scope owns** the scoped instances it constructed.
- **A provider owns** the singletons it constructed.
- **The caller owns** instances passed to `add_singleton(instance=...)`. Neither
  the provider nor a scope disposes them, even when a factory returns one.
- **Nobody owns transients.** `depi` does not track them after handing them
  back, so their hooks are never called. A transient that holds a resource must
  be closed by whoever resolved it — or registered scoped instead.
- **A factory's result belongs to the lifetime it is registered under**, unless
  it is a singleton or caller-supplied instance: a scoped factory that returns a
  singleton does not make the scope dispose it.

Never-resolved lazy singletons were never built, so there is nothing to dispose.

## Limitations

- **Disposing while resolutions are in flight is unsupported.** An instance that
  finishes construction on another thread or task after disposal began may not be
  disposed.
- **Transients are not tracked**, as above.

## Changes in pydepi 0.2

pydepi 0.1 awaited `__aexit__` on scoped instances during async scope exit, then
called `dispose()` on each. 0.2 never calls `__aexit__`, calls one hook per
instance, and disposes newest first. A class whose only cleanup is `__aexit__`
must add `aclose()`; one that must work with both versions can define `aclose()`
and an `__aexit__` that awaits it, as `httpx.AsyncClient` does. A disposed scope
now raises instead of building fresh instances.

## Framework integrations

Each adapter disposes the request scope when the request ends — Flask in
`teardown_request`, the ASGI adapters after the response body is sent, Django in
the middleware's `finally`. The async adapters (Quart, FastAPI, Django async)
dispose asynchronously, so async cleanup hooks are awaited; Flask and sync
Django dispose synchronously. No adapter disposes the root provider: do that
from your application's shutdown. See [Integrations](../integrations/index.md).

## Guidance

- Put per-request teardown on scoped services.
- For a process-wide resource that must be closed, make it a singleton built by
  `depi` (a class or a factory) and dispose the provider at shutdown — from the
  application's lifespan or `main()`'s `finally`.
- See [Releasing resources](../guides/resource-teardown.md) for worked examples.

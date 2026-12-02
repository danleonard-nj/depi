# Releasing resources

**Goal:** close what you open. `depi` disposes scoped instances when their scope
ends, and the singletons it built when you dispose the provider.

Background: [Disposal](../concepts/disposal.md).

## Per-request resources: make them scoped

A scoped instance with a `dispose()` method has it called when the scope ends:

```python
class UnitOfWork:
    def __init__(self, pool: ConnectionPool):
        self._conn = pool.acquire()
        self._tx = self._conn.begin()

    def commit(self) -> None:
        self._tx.commit()

    def dispose(self) -> None:
        self._tx.rollback_if_open()
        self._conn.release()

services.add_scoped(UnitOfWork)
```

```python
with provider.create_scope() as scope:
    uow = scope.resolve(UnitOfWork)
    ...
    uow.commit()
# dispose(): rolls back if commit() never ran, releases the connection
```

Under a web framework the adapter creates and disposes the request scope, so
`UnitOfWork` is cleaned up at the end of every request with no extra code.

## Async per-request resources: use `aclose()`

```python
class DbSession:
    async def aclose(self) -> None:
        await self._session.close()

services.add_scoped(DbSession)
```

An `async with` scope — and the async web adapters (Quart, FastAPI, async
Django) — await `aclose()`. The sync adapters (Flask, sync Django) cannot: the
resource stays open and a warning is logged.

`depi` calls one hook per instance — `dispose()`, else `aclose()`, else `close()`
— so a service holding both sync and async resources releases both from a single
`async def aclose()`. Do not also define `dispose()`, which would win.
`__aexit__` is never called; see [Disposal](../concepts/disposal.md).

## Disposal errors are logged, not raised

If an instance's cleanup hook raises, sync or async, `depi` catches it, logs a
warning (`logging.getLogger("depi.services")`), and continues disposing the rest.
Do not rely on the exception propagating. This holds for scopes and the provider
alike.

## Process-wide resources: dispose the provider

A singleton connection pool, HTTP client, or Kafka producer that `depi` built is
disposed with the provider. Use the provider as a context manager around the
application's lifetime:

```python
def main() -> None:
    with build_container() as provider:
        provider.resolve(App).run()
    # ConnectionPool.dispose() called here
```

For an async app, use `async with` (or `await provider.aclose()`), which awaits
`httpx.AsyncClient.aclose()` and `aiohttp.ClientSession.close()`. A synchronous
`dispose()` would leave them open:

```python
async def main() -> None:
    async with build_container() as provider:
        await (await provider.resolve_async(App)).run()
    # AsyncClient.aclose() awaited here
```

## Disposing the provider under a web framework

The adapters dispose request scopes but **never the root provider** — it is
yours, and may outlive one app (tests, several apps sharing a container).
Dispose it from the framework's shutdown point, after the server has stopped
taking requests: a request that starts after disposal fails with
`ContainerDisposedError`.

- **FastAPI / Starlette:** the app's lifespan. The `depi` middleware passes
  lifespan events through, so wrap your own:

    ```python
    @asynccontextmanager
    async def lifespan(app):
        async with provider:
            yield
    ```

- **Quart:** an `@app.after_serving` function that awaits `provider.aclose()`.
- **Flask:** WSGI has no shutdown event. Dispose the provider where you start
  the server (`try` / `finally` around `app.run()`), or accept process exit.
- **Django:** no shutdown signal. Under ASGI, wrap the application in your own
  lifespan handler; otherwise rely on process exit.

Singletons are disposed dependents-first. An instance you constructed yourself
and registered with `add_singleton(instance=...)` is not disposed: close it
yourself after disposing the provider.

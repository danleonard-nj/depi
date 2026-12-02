"""
Provider disposal: what a ServiceProvider owns and how it tears it down.

The provider owns the singletons it constructed (eagerly in build, or lazily on
first resolve), each once by identity, and nothing else. An instance handed to
add_singleton(instance=...) was built by the caller, so the caller closes it.
Each instance gets one hook: dispose(), else aclose(), else close().
"""

import gc
import warnings

import pytest

from depi import ContainerDisposedError, ServiceCollection, ServiceProvider


class Tracked:
    def __init__(self):
        self.disposed = False

    def dispose(self):
        self.disposed = True


class AsyncClient:
    """Shaped like httpx.AsyncClient."""

    def __init__(self):
        self.closed = False

    async def aclose(self):
        self.closed = True

    async def __aexit__(self, *exc):
        raise AssertionError('depi must not call __aexit__ on an unentered instance')


class ExplodingDisposer:
    def dispose(self):
        raise ValueError('disposal failed')


def test_lazily_resolved_singleton_is_disposed():
    services = ServiceCollection()
    services.add_singleton(Tracked)
    provider = services.build_provider()

    tracked = provider.resolve(Tracked)
    provider.dispose()

    assert tracked.disposed


def test_eager_and_factory_singletons_built_by_build_are_disposed():
    class Eager(Tracked):
        pass

    class FromFactory(Tracked):
        pass

    services = ServiceCollection()
    services.add_singleton(Eager, eager=True)
    services.add_singleton(FromFactory, factory=lambda _: FromFactory())
    provider = services.build_provider()

    eager = provider.resolve(Eager)
    from_factory = provider.resolve(FromFactory)
    provider.dispose()

    assert eager.disposed
    assert from_factory.disposed


def test_caller_supplied_instance_is_not_disposed():
    supplied = Tracked()
    services = ServiceCollection()
    services.add_singleton(Tracked, instance=supplied, eager=True)
    provider = services.build_provider()

    assert provider.resolve(Tracked) is supplied
    provider.dispose()

    assert not supplied.disposed


def test_forwarding_factory_does_not_take_ownership_of_a_caller_supplied_instance():
    class IConfig:
        pass

    supplied = Tracked()
    services = ServiceCollection()
    services.add_singleton(Tracked, instance=supplied)
    services.add_singleton(IConfig, factory=lambda p: p.resolve(Tracked))
    provider = services.build_provider()

    assert provider.resolve(IConfig) is supplied
    provider.dispose()

    assert not supplied.disposed


def test_forwarding_factory_singleton_is_disposed_once():
    calls = []

    class Repository:
        def dispose(self):
            calls.append(self)

    class IRepository:
        pass

    services = ServiceCollection()
    services.add_singleton(Repository)
    services.add_singleton(IRepository, factory=lambda p: p.resolve(Repository))
    provider = services.build_provider()

    assert provider.resolve(IRepository) is provider.resolve(Repository)
    provider.dispose()

    assert len(calls) == 1


def test_unresolved_lazy_singleton_is_not_constructed_to_dispose_it():
    constructed = []

    class Lazy(Tracked):
        def __init__(self):
            super().__init__()
            constructed.append(self)

    services = ServiceCollection()
    services.add_singleton(Lazy)
    services.build_provider().dispose()

    assert constructed == []


def test_dependents_are_disposed_before_their_dependencies():
    order = []

    class Pool:
        def dispose(self):
            order.append('pool')

    class Repository:
        def __init__(self, pool: Pool):
            self.pool = pool

        def dispose(self):
            order.append('repository')

    services = ServiceCollection()
    services.add_singleton(Pool)
    services.add_singleton(Repository)
    provider = services.build_provider()

    provider.resolve(Repository)
    provider.dispose()

    assert order == ['repository', 'pool']


def test_a_raising_disposer_does_not_abort_disposal(caplog):
    services = ServiceCollection()
    services.add_singleton(Tracked)
    services.add_singleton(ExplodingDisposer)
    provider = services.build_provider()

    tracked = provider.resolve(Tracked)
    provider.resolve(ExplodingDisposer)
    provider.dispose()

    assert tracked.disposed
    assert 'disposal failed' in caplog.text


def test_dispose_is_idempotent():
    calls = []

    class Counted:
        def dispose(self):
            calls.append(self)

    services = ServiceCollection()
    services.add_singleton(Counted)
    provider = services.build_provider()

    provider.resolve(Counted)
    provider.dispose()
    provider.dispose()

    assert len(calls) == 1


def test_one_hook_per_instance_in_priority_order():
    calls = []

    class All:
        def dispose(self):
            calls.append('dispose')

        def close(self):
            calls.append('close')

    class CloseOnly:
        def close(self):
            calls.append('close-only')

    services = ServiceCollection()
    services.add_singleton(All)
    services.add_singleton(CloseOnly)
    provider = services.build_provider()

    provider.resolve(All)
    provider.resolve(CloseOnly)
    provider.dispose()

    assert calls == ['close-only', 'dispose']


def test_sync_context_manager_disposes_on_exit():
    services = ServiceCollection()
    services.add_singleton(Tracked)

    with services.build_provider() as provider:
        tracked = provider.resolve(Tracked)

    assert tracked.disposed


def test_sync_dispose_leaves_async_resources_open_without_unawaited_warnings(caplog):
    class AsyncByFunction:
        async def aclose(self):
            raise AssertionError('must not be called synchronously')

    class AsyncByResult:
        """close() is a plain function returning a coroutine."""

        def __init__(self):
            self.closed = False

        def close(self):
            return self._close()

        async def _close(self):
            self.closed = True

    services = ServiceCollection()
    services.add_singleton(AsyncByFunction)
    services.add_singleton(AsyncByResult)
    provider = services.build_provider()
    provider.resolve(AsyncByFunction)
    by_result = provider.resolve(AsyncByResult)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        provider.dispose()
        gc.collect()

    assert not by_result.closed
    assert not [w for w in caught if 'never awaited' in str(w.message)]
    assert 'AsyncByFunction.aclose() is async' in caplog.text
    assert 'AsyncByResult.close() is async' in caplog.text


def test_aexit_only_instance_is_not_called_and_is_reported(caplog):
    class ContextOnly:
        async def __aexit__(self, *exc):
            raise AssertionError('must not be called')

    services = ServiceCollection()
    services.add_singleton(ContextOnly)
    provider = services.build_provider()
    provider.resolve(ContextOnly)
    provider.dispose()

    assert 'ContextOnly has __aexit__' in caplog.text


@pytest.mark.asyncio
async def test_async_exit_awaits_aclose_and_never_aexit():
    async def make_client(_) -> AsyncClient:
        return AsyncClient()

    services = ServiceCollection()
    services.add_singleton(AsyncClient, factory=make_client)

    async with ServiceProvider(services) as provider:
        await provider.build_async()
        client = await provider.resolve_async(AsyncClient)

    assert client.closed


@pytest.mark.asyncio
async def test_aclose_awaits_an_async_close_result():
    class Session:
        """Shaped like aiohttp.ClientSession: close() is a coroutine function."""

        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    services = ServiceCollection()
    services.add_singleton(Session)
    provider = services.build_provider()
    session = await provider.resolve_async(Session)

    await provider.aclose()

    assert session.closed


@pytest.mark.asyncio
async def test_aclose_runs_in_reverse_order_across_sync_and_async_hooks():
    order = []

    class Pool:
        async def aclose(self):
            order.append('pool')

    class Cache:
        def __init__(self, pool: Pool):
            self.pool = pool

        def dispose(self):
            order.append('cache')

    class Service:
        def __init__(self, cache: Cache):
            self.cache = cache

        async def aclose(self):
            order.append('service')

    services = ServiceCollection()
    services.add_singleton(Pool)
    services.add_singleton(Cache)
    services.add_singleton(Service)
    provider = services.build_provider()
    await provider.resolve_async(Service)

    await provider.aclose()

    assert order == ['service', 'cache', 'pool']


@pytest.mark.asyncio
async def test_a_failing_async_disposer_does_not_strand_the_rest(caplog):
    class Failing:
        async def aclose(self):
            raise ValueError('async disposal failed')

    class Dependent:
        def __init__(self, failing: Failing):
            self.failing = failing

        async def aclose(self):
            raise ValueError('dependent disposal failed')

    services = ServiceCollection()
    services.add_singleton(AsyncClient)
    services.add_singleton(Failing)
    services.add_singleton(Dependent)
    provider = services.build_provider()
    client = await provider.resolve_async(AsyncClient)
    await provider.resolve_async(Dependent)

    await provider.aclose()

    assert client.closed
    assert 'async disposal failed' in caplog.text
    assert 'dependent disposal failed' in caplog.text


def test_disposed_provider_refuses_cached_transient_and_scope_use():
    class Transient:
        pass

    services = ServiceCollection()
    services.add_singleton(Tracked)
    services.add_transient(Transient)
    provider = services.build_provider()
    provider.resolve(Tracked)
    provider.dispose()

    with pytest.raises(ContainerDisposedError):
        provider.resolve(Tracked)
    with pytest.raises(ContainerDisposedError):
        provider.resolve(Transient)
    with pytest.raises(ContainerDisposedError):
        provider.create_scope()
    with pytest.raises(ContainerDisposedError):
        provider.build()


@pytest.mark.asyncio
async def test_disposed_provider_refuses_async_resolution():
    services = ServiceCollection()
    services.add_singleton(Tracked)
    services.add_transient(AsyncClient)
    provider = services.build_provider()
    await provider.resolve_async(Tracked)
    await provider.aclose()

    with pytest.raises(ContainerDisposedError):
        await provider.resolve_async(Tracked)
    with pytest.raises(ContainerDisposedError):
        await provider.resolve_async(AsyncClient)


@pytest.mark.asyncio
async def test_existing_scope_refuses_to_resolve_after_provider_disposal():
    class Scoped:
        pass

    services = ServiceCollection()
    services.add_scoped(Scoped)
    provider = services.build_provider()
    scope = provider.create_scope()
    scope.resolve(Scoped)

    provider.dispose()

    with pytest.raises(ContainerDisposedError):
        scope.resolve(Scoped)
    with pytest.raises(ContainerDisposedError):
        await scope.resolve_async(Scoped)


def test_scoped_factory_returning_a_singleton_does_not_dispose_it():
    class Scoped:
        pass

    services = ServiceCollection()
    services.add_singleton(Tracked)
    services.add_scoped(Scoped, factory=lambda scope: scope.resolve(Tracked))
    provider = services.build_provider()

    with provider.create_scope() as scope:
        singleton = scope.resolve(Scoped)
    assert not singleton.disposed

    provider.dispose()
    assert singleton.disposed


def test_scoped_factory_returning_a_caller_supplied_instance_does_not_dispose_it():
    class Scoped:
        pass

    supplied = Tracked()
    services = ServiceCollection()
    services.add_singleton(Tracked, instance=supplied)
    services.add_scoped(Scoped, factory=lambda scope: scope.resolve(Tracked))
    provider = services.build_provider()

    with provider.create_scope() as scope:
        scope.resolve(Scoped)
    provider.dispose()

    assert not supplied.disposed


def test_providers_from_one_collection_own_independent_singletons():
    class Eager(Tracked):
        pass

    class FromFactory(Tracked):
        pass

    services = ServiceCollection()
    services.add_singleton(Eager, eager=True)
    services.add_singleton(FromFactory, factory=lambda _: FromFactory())
    services.add_singleton(Tracked)
    first = services.build_provider()
    second = services.build_provider()

    for service_type in (Eager, FromFactory, Tracked):
        assert first.resolve(service_type) is not second.resolve(service_type)
        assert services.get_container()[service_type].instance is None

    first.dispose()

    assert all(
        not second.resolve(service_type).disposed
        for service_type in (Eager, FromFactory, Tracked)
    )


def test_build_reuses_an_eager_singleton_a_factory_already_resolved():
    built = []

    class Eager:
        def __init__(self):
            built.append(self)

    class UsesEager:
        def __init__(self, eager):
            self.eager = eager

    services = ServiceCollection()
    services.add_singleton(UsesEager, factory=lambda p: UsesEager(p.resolve(Eager)))
    services.add_singleton(Eager, eager=True)
    provider = services.build_provider()

    assert len(built) == 1
    assert provider.resolve(UsesEager).eager is provider.resolve(Eager)


@pytest.mark.asyncio
async def test_build_async_after_build_does_not_rebuild():
    built = []

    class Eager:
        def __init__(self):
            built.append(self)

    services = ServiceCollection()
    services.add_singleton(Eager, eager=True)
    provider = services.build_provider()
    await provider.build_async()

    assert len(built) == 1

"""
depi – A Modern, Type-Safe Dependency Injection Framework for Python

Provides:
- Type-hinted constructor injection
- Singleton, Transient, and Scoped lifetimes
- Async factory and constructor support
"""

import logging
from threading import Lock, RLock
from functools import lru_cache
from typing import Any, Callable, Iterable, Optional
import asyncio
import inspect

from .exceptions import (
    AsyncFactoryError,
    CircularDependencyError,
    ContainerDisposedError,
    InvalidLifetimeError,
    MissingAnnotationError,
    ScopeRequiredError,
    UnknownLifetimeError,
    UnregisteredDependencyError,
)

logger = logging.getLogger(__name__)



def _reject_awaitable(_type: type, instance: Any) -> None:
    """
    Raise AsyncFactoryError for a factory result that must be awaited.

    Closes the coroutine first. Without that, abandoning it un-awaited emits
    "coroutine ... was never awaited" into the caller's logs on top of the
    exception, which points at the wrong thing.
    """
    close = getattr(instance, 'close', None)
    if close is not None:
        try:
            close()
        except Exception:  # pragma: no cover - defensive
            pass
    raise AsyncFactoryError(
        f"Factory for '{_type.__name__}' returned an awaitable. "
        f"Use resolve_async() to resolve async factories."
    )

def _cleanup_hook(instance: Any) -> Optional[Callable[[], Any]]:
    """
    The one method disposal calls on ``instance``: dispose(), else aclose(),
    else close(). __aexit__ is never called, since depi never entered the
    instance; one with no other hook is reported so its leak is not silent.
    """
    for name in ('dispose', 'aclose', 'close'):
        hook = getattr(instance, name, None)
        if callable(hook):
            return hook
    if hasattr(instance, '__aexit__'):
        logger.warning(
            f"{type(instance).__name__} has __aexit__ but no dispose(), aclose() "
            f"or close(); depi does not call __aexit__, so it was not released"
        )
    return None


def _dispose_instances(instances: Iterable[Any], owner: str) -> None:
    """
    Synchronously release each instance, in the order given. Failures are
    logged and the rest are still released: disposal runs in teardown paths
    where an exception would strand every resource after the failing one.

    An async hook cannot be awaited here, so its resource is left open and
    reported. A coroutine returned by a hook that did not look async is closed
    unawaited so it does not warn later; other awaitables are left alone.
    """
    for instance in instances:
        hook = _cleanup_hook(instance)
        if hook is None:
            continue
        if inspect.iscoroutinefunction(hook):
            result = None
        else:
            try:
                result = hook()
            except Exception as e:
                logger.warning(f"Error disposing {owner} instance: {e}")
                continue
            if not inspect.isawaitable(result):
                continue
            if inspect.iscoroutine(result):
                result.close()
        logger.warning(
            f"{type(instance).__name__}.{hook.__name__}() is async and was not "
            f"awaited by synchronous disposal; release the {owner} with aclose() "
            f"or 'async with' instead"
        )


async def _adispose_instances(instances: Iterable[Any], owner: str) -> None:
    """Async counterpart of _dispose_instances: awaits awaitable hook results."""
    for instance in instances:
        hook = _cleanup_hook(instance)
        if hook is None:
            continue
        try:
            result = hook()
            if inspect.isawaitable(result):
                await result
        except Exception as e:
            logger.warning(f"Error disposing {owner} instance: {e}")


def _raise_disposed(owner: str) -> None:
    raise ContainerDisposedError(f"Cannot use a {owner} after it has been disposed.")


@lru_cache(maxsize=None)
def get_signature(fn):
    return inspect.signature(fn, eval_str=True)


class Lifetime:
    """
    Supported lifetimes for registered dependencies.
    """
    Singleton = 'singleton'
    Transient = 'transient'
    Scoped = 'scoped'


class ConstructorDependency:
    """
    Represents a single constructor parameter dependency.

    Attributes:
        name:        Name of the parameter in the constructor.
        dependency_type: The type annotation required.
    """

    __slots__ = ("name", "dependency_type")

    def __init__(self, name: str, _type: type):
        self.name = name
        self.dependency_type = _type


class DependencyRegistration:
    """
    Holds metadata and factory logic for a single registered service.

    Attributes:
        dependency_type:     The abstract/base type.
        implementation_type: The concrete class to instantiate.
        lifetime:            Lifetime.Singleton, Transient, or Scoped.
        instance:            Stored instance for singletons.
        factory:             Optional callable(provider) → instance.
        constructor_params:  List of ConstructorDependency for auto-injection.
    """
    __slots__ = (
        "dependency_type", "implementation_type", "lifetime", "instance", "factory",
        "eager", "constructor_params", "_type_name", "_resolver_fn"
    )

    def __hash__(self):
        return hash(self.implementation_type)

    def __eq__(self, other):
        return isinstance(other, DependencyRegistration) and \
            self.implementation_type == other.implementation_type

    def __init__(
        self,
        dependency_type: type,
        lifetime: str,
        implementation_type: Optional[type] = None,
        instance: Any = None,
        factory: Callable[['DependencyRegistration'], Any] = None,
        eager: bool = False,
        constructor_params: list[ConstructorDependency] = None,
        resolver_fn: Optional[Callable] = None
    ):
        self.dependency_type = dependency_type
        self.lifetime = lifetime
        self.implementation_type = implementation_type or dependency_type
        self.instance = instance
        self.factory = factory
        self.eager = eager
        self.constructor_params = constructor_params or []
        self._type_name = self.implementation_type.__name__
        self._resolver_fn = resolver_fn

    def activate(
        self,
        provider=None
    ) -> Any:
        """
        Instantiate this service according to its lifetime and factory/constructor logic.
        """
        if not self.constructor_params:
            instance = self.implementation_type()
        else:
            kwargs = {param.name: provider.resolve(param.dependency_type) for param in self.constructor_params}
            instance = self.implementation_type(**kwargs)
        return instance

    async def activate_async(
        self,
        provider=None
    ) -> Any:
        """
        Async variant of activate, supporting coroutine factories and constructors.
        """
        if not self.constructor_params:
            return self.implementation_type()
        else:
            kwargs = {}
            for param in self.constructor_params:
                kwargs[param.name] = await provider.resolve_async(param.dependency_type)
            return self.implementation_type(**kwargs)


class ServiceCollection:
    """
    Collects service registrations before building a ServiceProvider.
    """

    __slots__ = ("_container",)

    def __init__(self):
        self._container: dict[type, DependencyRegistration] = {}

    def get_type_dependencies(self, _type: type) -> list[ConstructorDependency]:
        """
        Inspect __init__ signature to auto-discover constructor dependencies.
        """
        params = get_signature(_type).parameters
        deps = []
        for name, param in params.items():
            if param.annotation == inspect.Parameter.empty:
                raise MissingAnnotationError(
                    f"Missing type annotation for parameter '{name}' in {_type.__name__}")
            deps.append(ConstructorDependency(name=name, _type=param.annotation))
        return deps

    def add(
        self,
        dependency_type: type,
        implementation_type: Optional[type] = None,
        **kwargs
    ):
        """
        Shorthand to register a service (default: Transient).
        """
        kwargs.setdefault('lifetime', Lifetime.Transient)
        self._register_dependency(dependency_type, implementation_type, **kwargs)

    def add_singleton(
        self,
        dependency_type: type,
        implementation_type: Optional[type] = None,
        instance: Any = None,
        factory: Callable = None,
        eager: bool = False
    ) -> None:
        """
        Register a singleton service.

        `eager`: If True, construct the singleton during build()/build_async()
        instead of lazily on first resolve().
        """
        self._register_dependency(
            dependency_type=dependency_type,
            implementation_type=implementation_type,
            lifetime=Lifetime.Singleton,
            instance=instance,
            factory=factory,
            eager=eager
        )

    def add_transient(
        self,
        dependency_type: type,
        implementation_type: Optional[type] = None,
        factory: Callable = None
    ) -> None:
        """Register a transient service."""
        self._register_dependency(
            dependency_type=dependency_type,
            implementation_type=implementation_type,
            lifetime=Lifetime.Transient,
            factory=factory
        )

    def add_scoped(
        self,
        dependency_type: type,
        implementation_type: Optional[type] = None,
        factory: Callable = None
    ) -> None:
        """Register a scoped service."""
        self._register_dependency(
            dependency_type=dependency_type,
            implementation_type=implementation_type,
            lifetime=Lifetime.Scoped,
            factory=factory
        )

    def register_many(self, types: list[type], lifetime: str = Lifetime.Transient):
        """
        Bulk-register multiple types with the same lifetime.
        """
        for t in types:
            self._register_dependency(
                dependency_type=t,
                implementation_type=None,
                lifetime=lifetime
            )

    def _register_dependency(
        self,
        dependency_type: type,
        implementation_type: Optional[type],
        **kwargs
    ) -> None:
        """
        Internal helper to create and store a DependencyRegistration.
        """
        impl = implementation_type or dependency_type

        # A factory or a pre-built instance is never constructed by depi, so its
        # constructor is not inspected and its parameters are not dependencies.
        needs_construction = (
            kwargs.get('factory') is None
            and kwargs.get('instance') is None
        )
        constructor_params = (
            self.get_type_dependencies(impl)
            if needs_construction else []
        )

        def resolver_fn(provider, *_):
            return impl(
                **{
                    param.name: provider.resolve(param.dependency_type)
                    for param in constructor_params
                }
            )

        reg = DependencyRegistration(
            dependency_type=dependency_type,
            implementation_type=impl,
            constructor_params=constructor_params,
            resolver_fn=resolver_fn,
            **kwargs
        )
        self._container[dependency_type] = reg

    def get_container(self) -> dict[type, DependencyRegistration]:
        """Expose raw registration dictionary."""
        return self._container

    def build_provider(self, eager_all: bool = False) -> 'ServiceProvider':
        """
        Finalize registrations and return a built ServiceProvider.

        `eager_all`: If True, mark every singleton registration as eager so
        all singletons are constructed during build() (pre-lazy behavior),
        instead of only those explicitly registered with eager=True.
        """
        if eager_all:
            for reg in self._container.values():
                if reg.lifetime == Lifetime.Singleton:
                    reg.eager = True
        provider = ServiceProvider(self)
        provider.build()
        return provider


class ServiceProvider:
    """
    Resolves and caches instances according to registration metadata.

    Key methods:
      - resolve(type)      → sync instance
      - resolve_async(type)→ async instance
      - build() / build_async() → pre-instantiate singletons
      - create_scope() → new ServiceScope for scoped lifetimes
      - dispose() / async with → dispose the singletons it constructed
    """

    __slots__ = (
        '_service_collection', '_dependency_lookup', '_dependencies', '_singleton_instances',
        '_cache', '_cache_lock', '_singletons', '_factories', '_transients',
        '_async_singleton_locks', '_async_lock_dict_lock', '_owned_instances',
        '_owned_ids', '_external_ids', '_disposed'
    )

    def __init__(self, service_collection: ServiceCollection):
        self._service_collection = service_collection
        self._dependency_lookup = service_collection.get_container()
        self._dependencies = list(self._dependency_lookup.values())
        self._singleton_instances: dict[type, Any] = {}
        self._cache: dict = {}
        # RLock (not Lock) is required: singleton A's constructor may call
        # resolve(B) while this lock is held. RLock lets the same thread
        # re-enter, preventing deadlock during recursive singleton construction.
        self._cache_lock = RLock()
        # Per-type asyncio.Lock objects for coroutine-safe lazy singleton
        # creation. Lazily populated; the dict itself is protected by a small
        # sync Lock held only while reading or inserting lock objects.
        self._async_singleton_locks: dict[type, asyncio.Lock] = {}
        self._async_lock_dict_lock = Lock()
        # Singletons this provider constructed, distinct by identity, in
        # construction order. A dependency finishes construction before its
        # dependent, so disposing in reverse tears dependents down first.
        # Instances passed to add_singleton(instance=...) belong to the caller
        # and are never owned, even when a forwarding factory returns one.
        # Scopes consult both id sets so a scoped factory that returns a
        # singleton does not make the scope dispose it.
        self._owned_instances: list[Any] = []
        self._owned_ids: set[int] = set()
        self._external_ids = {
            id(reg.instance)
            for reg in self._dependencies
            if reg.instance is not None
        }
        self._disposed = False
        self._initialize_provider()

    def _initialize_provider(self) -> None:
        """Partition registrations by lifetime and factory presence."""
        self._singletons = [
            d for d in self._dependencies
            if d.lifetime == Lifetime.Singleton and not d.factory
        ]
        self._factories = [
            d for d in self._dependencies
            if d.lifetime == Lifetime.Singleton and d.factory
        ]
        self._transients = [
            d for d in self._dependencies
            if d.lifetime == Lifetime.Transient
        ]

    def resolve(self, _type: type) -> Any:
        """
        Resolve a registered service synchronously.
        Optimized with fast path for singletons and minimal locking.
        """
        reg = self._get_registered_dependency(_type)
        lifetime = reg.lifetime

        if lifetime == Lifetime.Singleton:
            # Use registration.dependency_type as the consistent cache key.
            dep_type = reg.dependency_type
            cache = self._singleton_instances

            instance = cache.get(dep_type)
            if instance is not None:
                return instance
            # Disposal empties the cache, so a disposed provider always lands here.
            if self._disposed:
                _raise_disposed('ServiceProvider')

            # RLock allows the same thread to re-enter while constructing a
            # singleton whose constructor itself calls resolve() for another
            # singleton (e.g. A.__init__ calls resolve(B)).
            with self._cache_lock:
                instance = cache.get(dep_type)
                if instance is not None:
                    return instance

                if reg.factory:
                    instance = reg.factory(self)
                    if inspect.isawaitable(instance):
                        _reject_awaitable(_type, instance)
                elif reg.instance is not None:
                    instance = reg.instance
                else:
                    instance = reg.activate(self)

                self._own(instance)
                cache[dep_type] = instance
                return instance

        elif lifetime == Lifetime.Transient:
            if self._disposed:
                _raise_disposed('ServiceProvider')
            if reg.factory:
                instance = reg.factory(self)
                if inspect.isawaitable(instance):
                    _reject_awaitable(_type, instance)
                return instance
            return reg.activate(self)

        elif lifetime == Lifetime.Scoped:
            raise ScopeRequiredError("Scoped resolution requires a scope. Call provider.create_scope().")

        raise UnknownLifetimeError(f"Unknown lifetime: {lifetime}")

    async def resolve_async(self, _type: type) -> Any:
        """
        Resolve a registered service asynchronously.
        Optimized with fast path for singletons and minimal locking.
        """
        reg = self._get_registered_dependency(_type)

        if reg.lifetime == Lifetime.Singleton:
            # Use registration.dependency_type as the consistent cache key.
            dep_type = reg.dependency_type

            # Fast path: lock-free cache check (covers 99% of singleton calls)
            instance = self._singleton_instances.get(dep_type)
            if instance is not None:
                return instance
            if self._disposed:
                _raise_disposed('ServiceProvider')

            # Per-type asyncio.Lock is required for coroutine-safe lazy singleton
            # construction. A single global async lock would deadlock when singleton
            # A's constructor awaits resolve_async(B) — both would compete for the
            # same lock. Per-type locks let independent singletons be built
            # concurrently without blocking each other.
            #
            # The dict lock is held only long enough to read or create the asyncio.Lock
            # object; it is never held across an await.
            with self._async_lock_dict_lock:
                lock = self._async_singleton_locks.get(dep_type)
                if lock is None:
                    lock = asyncio.Lock()
                    self._async_singleton_locks[dep_type] = lock

            async with lock:
                # Double-check after acquiring the per-type async lock.
                instance = self._singleton_instances.get(dep_type)
                if instance is not None:
                    return instance

                if reg.factory:
                    inst = reg.factory(self)
                    if inspect.isawaitable(inst):
                        inst = await inst
                    instance = inst
                elif reg.instance is not None:
                    # Supplied by the caller through add_singleton(instance=...)
                    instance = reg.instance
                else:
                    # Lazy singleton via async constructor injection
                    instance = await reg.activate_async(self)

                self._own(instance)
                self._singleton_instances[dep_type] = instance
                return instance

        elif reg.lifetime == Lifetime.Transient:
            if self._disposed:
                _raise_disposed('ServiceProvider')
            if reg.factory:
                inst = reg.factory(self)
                return await inst if inspect.isawaitable(inst) else inst
            else:
                return await reg.activate_async(self)

        elif reg.lifetime == Lifetime.Scoped:
            raise ScopeRequiredError("Scoped resolution requires a scope. Call provider.create_scope().")

        raise UnknownLifetimeError(f"Unknown lifetime: {reg.lifetime}")

    def is_registered(self, _type: type) -> bool:
        """
        Return True if ``_type`` has a registration.

        Integrations use this to decide whether an annotated view-function
        parameter is something depi owns, or something the web framework will
        supply (a path converter, a query argument).
        """
        return _type in self._dependency_lookup

    def _get_registered_dependency(
        self,
        implementation_type: type,
        requesting_type: Optional[DependencyRegistration] = None
    ) -> DependencyRegistration:
        """
        Lookup registration or error out, optionally showing context.
        """
        reg = self._dependency_lookup.get(implementation_type)
        if reg:
            return reg
        if requesting_type:
            raise UnregisteredDependencyError(
                f"Failed to locate registration for '{implementation_type.__name__}' "
                f"while instantiating '{requesting_type._type_name}'"
            )
        raise UnregisteredDependencyError(
            f"Failed to locate registration for '{implementation_type.__name__}'")

    def _validate_dependencies(self) -> None:
        """
        Validate dependency lifetimes to prevent invalid lifetime combinations.

        Rules:
        - Singletons cannot depend on transient services (only a single instance
          of the transient dependency would be injected during instantiation of the
          singleton, which is not the intended behavior of a transient dependency)
        - Singletons cannot depend on scoped services (the scoped instance would be
          resolved once during singleton creation and reused, breaking scope isolation)
        """
        for reg in self._dependencies:
            if reg.lifetime == Lifetime.Singleton:
                # Only validate constructor-injected dependencies (not factory-based)
                # Factory-based registrations don't have constructor_params
                if not reg.constructor_params:
                    continue

                for param in reg.constructor_params:
                    dep_reg = self._dependency_lookup.get(param.dependency_type)
                    if dep_reg is None:
                        continue  # Missing dependency will be caught elsewhere

                    if dep_reg.lifetime == Lifetime.Transient:
                        raise InvalidLifetimeError(
                            f"Singleton '{reg._type_name}' cannot depend on transient "
                            f"'{dep_reg._type_name}'. Transient dependencies would only "
                            f"be instantiated once during singleton creation, which is "
                            f"not the intended behavior of a transient service."
                        )
                    if dep_reg.lifetime == Lifetime.Scoped:
                        raise InvalidLifetimeError(
                            f"Singleton '{reg._type_name}' cannot depend on scoped "
                            f"'{dep_reg._type_name}'. Scoped dependencies would only "
                            f"be instantiated once during singleton creation, breaking "
                            f"scope isolation."
                        )

    def _walk_dependencies(
        self,
        roots: list[DependencyRegistration],
        *,
        strict: bool,
        collect_order: bool,
    ) -> Optional[list[DependencyRegistration]]:
        """
        DFS over the dependency graph rooted at `roots`, raising on cycles.

        strict=True   -> raise on an unregistered dependency, with the requesting
                         type for context. Used for the singleton build pass, where a
                         missing dependency is a hard build-time error.
        strict=False  -> skip unregistered dependencies. Used for the whole-graph
                         cycle check, where missing transient/scoped deps are left to
                         surface at resolve time.
        collect_order -> when True, return registrations in dependency-first order (a
                         valid instantiation order); when False, return None.
        """
        visited: set = set()
        visiting: set = set()
        # `visiting` answers "is this on the current path" in O(1); `path` keeps
        # the same registrations in order so a cycle can be reported as the
        # chain that produced it rather than just the type it was noticed at.
        path: list = []
        order: Optional[list] = [] if collect_order else None

        def dfs(reg: DependencyRegistration):
            if reg in visited:
                return
            if reg in visiting:
                # Trim the path to where this type first appeared, then close
                # the loop, so the message shows only the cycle itself and not
                # whatever chain happened to lead into it.
                cycle = path[path.index(reg):] + [reg]
                chain = ' -> '.join(r._type_name for r in cycle)
                raise CircularDependencyError(f"Cyclic dependency detected: {chain}")
            visiting.add(reg)
            path.append(reg)
            for param in reg.constructor_params:
                if strict:
                    dep = self._get_registered_dependency(param.dependency_type, reg)
                else:
                    dep = self._dependency_lookup.get(param.dependency_type)
                    if dep is None:
                        continue
                dfs(dep)
            path.pop()
            visiting.discard(reg)
            visited.add(reg)
            if order is not None:
                order.append(reg)

        for reg in roots:
            dfs(reg)
        return order

    def build(self) -> 'ServiceProvider':
        """
        Validate and order every singleton registration, but only construct
        factories and singletons explicitly marked eager=True. Other
        singletons are validated/ordered here and constructed lazily on
        first resolve().
        """
        if self._disposed:
            _raise_disposed('ServiceProvider')
        # Validate dependencies before building
        self._validate_dependencies()
        # whole-graph cycle check across every lifetime (lenient on missing deps)
        self._walk_dependencies(self._dependencies, strict=False, collect_order=False)

        to_build = [d for d in self._dependencies if d.lifetime == Lifetime.Singleton]
        # strict ordered pass validates/orders all singletons, even lazy ones
        sorted_deps = self._walk_dependencies(to_build, strict=True, collect_order=True)
        for reg in sorted_deps:
            if not (reg.factory or reg.eager):
                continue
            # Already built while resolving an earlier registration's
            # dependencies (a factory may resolve an eager singleton).
            if reg.dependency_type in self._singleton_instances:
                continue
            if reg.instance is not None:
                inst = reg.instance
            else:
                if reg.factory:
                    inst = reg.factory(self)
                    # support coroutine factories
                    if asyncio.iscoroutine(inst):
                        try:
                            # Probe only: raises RuntimeError when there is no
                            # running loop, which the except branch below handles.
                            asyncio.get_running_loop()
                            # run in separate thread if already in event loop
                            import concurrent.futures
                            with concurrent.futures.ThreadPoolExecutor() as ex:
                                inst = ex.submit(asyncio.run, inst).result()
                        except RuntimeError:
                            inst = asyncio.run(inst)
                else:
                    inst = reg.activate(self)
            self._own(inst)
            with self._cache_lock:
                self._singleton_instances[reg.dependency_type] = inst
        return self

    async def build_async(self) -> 'ServiceProvider':
        """
        Async variant of build(): validates/orders every singleton, but only
        constructs factories and singletons explicitly marked eager=True.
        """
        if self._disposed:
            _raise_disposed('ServiceProvider')
        # Validate dependencies before building
        self._validate_dependencies()
        # whole-graph cycle check across every lifetime (lenient on missing deps)
        self._walk_dependencies(self._dependencies, strict=False, collect_order=False)

        to_build = [d for d in self._dependencies if d.lifetime == Lifetime.Singleton]
        # strict ordered pass validates/orders all singletons, even lazy ones
        sorted_deps = self._walk_dependencies(to_build, strict=True, collect_order=True)
        for reg in sorted_deps:
            if not (reg.factory or reg.eager):
                continue
            if reg.dependency_type in self._singleton_instances:
                continue
            if reg.instance is not None:
                inst = reg.instance
            elif reg.factory:
                inst = reg.factory(self)
                if asyncio.iscoroutine(inst):
                    inst = await inst
            else:
                inst = await reg.activate_async(self)
            self._own(inst)
            with self._cache_lock:
                self._singleton_instances[reg.dependency_type] = inst
        return self

    def create_scope(self) -> 'ServiceScope':
        """Begin a new scoped lifetime context."""
        if self._disposed:
            _raise_disposed('ServiceProvider')
        return ServiceScope(self)

    def _own(self, instance: Any) -> None:
        """Record a singleton this provider constructed, once per object."""
        key = id(instance)
        if key in self._owned_ids or key in self._external_ids:
            return
        self._owned_ids.add(key)
        self._owned_instances.append(instance)

    def _begin_disposal(self) -> list[Any]:
        """Mark disposed and hand back the owned singletons, newest first."""
        self._disposed = True
        self._singleton_instances.clear()
        owned, self._owned_instances = self._owned_instances, []
        owned.reverse()
        return owned

    def __enter__(self) -> 'ServiceProvider':
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.dispose()

    async def __aenter__(self) -> 'ServiceProvider':
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.aclose()

    def dispose(self) -> None:
        """
        Release the singletons this provider constructed, dependents first,
        calling each one's dispose(), aclose() or close() (the first it has).

        Synchronous: an async hook cannot be awaited, so that resource is left
        open and a warning is logged. Use ``aclose()`` when any singleton needs
        async cleanup. Instances registered with ``add_singleton(instance=...)``
        are left for the caller. Failures are logged and the rest are still
        released. Afterwards resolving, building or creating a scope raises
        ContainerDisposedError; a second call does nothing. Scopes created from
        this provider keep their own instances but can no longer resolve.
        """
        _dispose_instances(self._begin_disposal(), owner='singleton')

    async def aclose(self) -> None:
        """Async ``dispose()``: awaits async hooks such as ``AsyncClient.aclose()``."""
        await _adispose_instances(self._begin_disposal(), owner='singleton')


class ServiceScope:
    """
    Provides scoped resolution: Singleton → cascades to provider, Transient → new each call,
    Scoped → one per scope instance.
    """

    __slots__ = (
        '_provider', '_scoped_instances', '_dependency_lookup',
        '_cache', '_cache_lock', '_async_locks', '_disposed'
    )

    def __init__(self, provider: ServiceProvider):
        self._provider = provider
        self._scoped_instances: dict[type, Any] = {}
        self._dependency_lookup = provider._dependency_lookup
        self._cache: dict = {}
        self._cache_lock = Lock()
        # Per-type locks for scoped construction in resolve_async. A scope is
        # driven from a single event loop, so plain dict access is enough here.
        self._async_locks: dict[type, asyncio.Lock] = {}
        self._disposed = False

    def __enter__(self) -> 'ServiceScope':
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.dispose()

    async def __aenter__(self) -> 'ServiceScope':
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.aclose()

    def resolve(self, _type: type) -> Any:
        """
        Resolve ``_type`` against this scope.

        Singletons cascade to the root provider; scoped services return the
        one instance held by this scope (constructing it on first request);
        transients are built fresh on every call.

        Raises:
            UnregisteredDependencyError: ``_type`` has no registration.
            AsyncFactoryError: ``_type`` has an async factory; use
                ``resolve_async``.
        """
        provider = self._provider
        if self._disposed or provider._disposed:
            _raise_disposed('ServiceScope' if self._disposed else 'ServiceProvider')
        reg = provider._get_registered_dependency(_type)
        life = reg.lifetime

        # Singleton always via root provider
        if life == Lifetime.Singleton:
            return provider.resolve(_type)

        insts = self._scoped_instances

        # Scoped: return cached if present
        if life == Lifetime.Scoped:
            inst = insts.get(_type)
            if inst is not None:
                return inst

        # Transient or new Scoped instance
        factory = reg.factory
        if factory:
            inst = factory(self)
            # Same guard ServiceProvider.resolve applies. Without it an async
            # factory resolved through a scope returns an un-awaited coroutine,
            # which then fails far away from its cause -- and scopes are what
            # every web integration resolves through.
            if inspect.isawaitable(inst):
                _reject_awaitable(_type, inst)
        else:
            # your precompiled sync resolver
            inst = reg._resolver_fn(self)

        # Cache scoped
        if life is Lifetime.Scoped:
            insts[_type] = inst

        return inst

    async def resolve_async(self, _type: type) -> Any:
        """
        Async variant of ``resolve``.

        Awaits async factories and async constructor dependencies. Scoped
        instances are cached for the life of the scope, so a repeated
        resolution returns the same object without re-awaiting.

        Raises:
            UnregisteredDependencyError: ``_type`` has no registration.
        """
        provider = self._provider
        if self._disposed or provider._disposed:
            _raise_disposed('ServiceScope' if self._disposed else 'ServiceProvider')
        reg = provider._get_registered_dependency(_type)
        life = reg.lifetime

        # Singleton via root provider
        if life is Lifetime.Singleton:
            return await provider.resolve_async(_type)

        if life is not Lifetime.Scoped:
            return await self._construct_async(reg)

        insts = self._scoped_instances
        inst = insts.get(_type)
        if inst is not None:
            return inst

        # Coroutines that both miss the cache while construction is suspended
        # would each build an instance, and the one overwritten in the cache
        # would never be disposed. The per-type lock makes later callers wait
        # and reuse the first instance, as ServiceProvider does for singletons.
        lock = self._async_locks.get(_type)
        if lock is None:
            lock = self._async_locks[_type] = asyncio.Lock()

        async with lock:
            inst = insts.get(_type)
            if inst is not None:
                return inst

            inst = await self._construct_async(reg)
            insts[_type] = inst
            return inst

    async def _construct_async(self, reg: DependencyRegistration) -> Any:
        factory = reg.factory
        if factory:
            inst = factory(self)
            if asyncio.iscoroutine(inst):
                inst = await inst
            return inst
        return await reg.activate_async(self)

    def is_registered(self, _type: type) -> bool:
        """Return True if ``_type`` has a registration. See ServiceProvider.is_registered."""
        return _type in self._dependency_lookup

    def dispose(self) -> None:
        """
        Release this scope's instances, newest first, calling each one's
        dispose(), aclose() or close() (the first it has).

        Synchronous: an async hook cannot be awaited, so that resource is left
        open and a warning is logged; use ``aclose()`` or ``async with``.
        Failures are logged and the rest are still released. Afterwards the
        scope refuses to resolve; a second call does nothing.
        """
        _dispose_instances(self._begin_disposal(), owner='scoped')

    async def aclose(self) -> None:
        """Async ``dispose()``: awaits async hooks."""
        await _adispose_instances(self._begin_disposal(), owner='scoped')

    def _begin_disposal(self) -> list[Any]:
        """
        Mark disposed and hand back the distinct scoped instances, newest first.

        A scoped factory may return a singleton or a caller-owned instance;
        those are not the scope's to release.
        """
        self._disposed = True
        provider = self._provider
        seen: set[int] = set()
        instances = []
        for instance in reversed(self._scoped_instances.values()):
            key = id(instance)
            if key in seen or key in provider._owned_ids or key in provider._external_ids:
                continue
            seen.add(key)
            instances.append(instance)
        self._scoped_instances.clear()
        self._cache.clear()
        return instances

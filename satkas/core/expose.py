"""Remote API registry.

@expose records which core members a remote client may reach and how. It
returns functions and properties unchanged, so in-process code calls the real
objects with no wrapper. Only a replica class is touched: its mutators are
wrapped so a server can push each change, which costs one check on a None hook
when no server runs.
"""

import functools
import inspect
from dataclasses import dataclass, field

REGISTRY = {}           # public path -> Spec, filled at import time
_replicate_hook = None  # server sets it: hook(spec, obj, method, args, kwargs)
_depth = 0              # replica mutator nesting; only the outermost call is pushed

_MEMBER_KINDS = {'async': ('call', True), 'mirror': ('mirror', False),
                 'observer': ('observer', False)}


@dataclass(frozen=True)
class Spec:
    path: str            # public path, e.g. '/taker/pay_swap_invoice'
    owner: str           # object path, e.g. '/taker'
    attr: str            # Python name on the owner, e.g. '_pay_invoice_resolved'
    kind: str            # call | fire | mirror | observer | mount | replica | table
    is_async: bool = False
    is_property: bool = False   # a mirror read as an attribute, not called
    callbacks: dict = field(default_factory=dict)  # param -> payload type name ('SwapEvent' or None)
    objects: dict = field(default_factory=dict)    # param -> allowed base name ('SwapInteraction')
    cancel_if: str | None = None   # owner attr checked before a remote cancel ('can_cancel')
    members: dict = field(default_factory=dict)    # mount: member name -> 'async' | 'mirror' | 'observer'
    mutators: tuple = ()           # replica: methods whose calls are pushed to clients
    table: dict = field(default_factory=dict)      # model, key, where, writable, insert, exclude, coarse


def _register(spec):
    if spec.path in REGISTRY:
        raise TypeError(f'{spec.path} is exposed twice')
    REGISTRY[spec.path] = spec


def expose(path, *, mirror=False, observer=False, callbacks=None, objects=None,
           cancel_if=None, members=None, replica=None, table=False, key='id',
           where=None, writable=(), insert=False, exclude=(), coarse=None):
    if not path.startswith('/') or path.endswith('/') or path.count('/') < 2:
        raise TypeError(f'bad expose path {path!r}')
    owner = path.rsplit('/', 1)[0]
    callbacks, objects = dict(callbacks or {}), dict(objects or {})

    def expose_function(fn):
        is_async = inspect.iscoroutinefunction(fn)
        params = inspect.signature(fn).parameters
        for name in {**callbacks, **objects}:
            if name not in params:
                raise TypeError(f'{path}: no parameter {name!r}')
        if mirror:
            if is_async or list(params) != ['self']:
                raise TypeError(f'{path}: a mirror is sync and takes only self')
            kind = 'mirror'
        elif observer:
            if is_async or not callbacks:
                raise TypeError(f'{path}: an observer is sync and names its callback')
            kind = 'observer'
        else:
            kind = 'call' if is_async else 'fire'
        if cancel_if and kind != 'call':
            raise TypeError(f'{path}: cancel_if needs an async call')
        _register(Spec(path, owner, fn.__name__, kind, is_async,
                       callbacks=callbacks, objects=objects, cancel_if=cancel_if))
        return fn

    def expose_property(prop):
        attr = prop.fget.__name__
        if members is None:
            _register(Spec(path, owner, attr, 'mirror', is_property=True))
            return prop
        for name, member in members.items():
            if member not in _MEMBER_KINDS:
                raise TypeError(f'{path}/{name}: unknown member kind {member!r}')
            kind, is_async = _MEMBER_KINDS[member]
            _register(Spec(f'{path}/{name}', path, name, kind, is_async,
                           callbacks={'callback': None} if kind == 'observer' else {}))
        _register(Spec(path, owner, attr, 'mount', members=dict(members)))
        return prop

    def expose_class(cls):
        if table:
            for name in (key, *writable, *exclude, *(coarse or {})):
                if name not in cls._meta.fields:
                    raise TypeError(f'{path}: {cls.__name__} has no field {name!r}')
            _register(Spec(path, owner, cls.__name__, 'table', table=dict(
                model=cls, key=key, where=where, writable=tuple(writable),
                insert=insert, exclude=tuple(exclude), coarse=dict(coarse or {}))))
            return cls
        if not replica:
            raise TypeError(f'{path}: a class needs replica=(...) or table=True')
        for name in ('dump', 'load', *replica):
            if not callable(getattr(cls, name, None)):
                raise TypeError(f'{path}: {cls.__name__} has no method {name!r}')
        spec = Spec(path, owner, cls.__name__, 'replica', mutators=tuple(replica))
        for name in replica:
            setattr(cls, name, _pushing(spec, name, getattr(cls, name)))
        _register(spec)
        return cls

    def decorate(target):
        if isinstance(target, type):
            return expose_class(target)
        if isinstance(target, property):
            return expose_property(target)
        if inspect.isfunction(target):
            return expose_function(target)
        raise TypeError(f'{path}: cannot expose {target!r}')

    return decorate


def _pushing(spec, name, fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        global _depth
        _depth += 1
        try:
            result = fn(self, *args, **kwargs)
        finally:
            _depth -= 1
        if _depth == 0 and _replicate_hook is not None:
            _replicate_hook(spec, self, name, args, kwargs)
        return result
    return wrapper

"""Client side of the remote API: proxies that look like the in-process core.

RemoteRuntime stands in for Runtime. Its taker, service_manager and taker_p2p
are Proxy objects built from the daemon's snapshot, so callers keep writing
app.taker.query_price(...) or app.service_manager.kaspad_service.as_dict().
Mirrors are answered from a cache the daemon keeps fresh, so sync reads never
block the UI loop. Callables and SwapInteraction objects passed as arguments
stay here; the daemon calls back into them over the socket.

The exposed tables are copied into the in-memory database (SATKAS_DB_PATH set
to ':memory:' before satkas is imported), so models are queried locally. A
save() on a replicated row is forwarded to the daemon, whose next push brings
back the row with the daemon's id.
"""

import asyncio
import inspect
import itertools
import json
import logging

import aiohttp

from satkas.core.db import models
from satkas.core.p2p.orderbook import Orderbook
from satkas.core.swapper.swap_events import SwapEvent
from satkas.core.swapper.swap_interaction import SwapInteraction
from satkas.remote.wire import encode, error_frame, error_from

logger = logging.getLogger('remote_client')

ROOTS = ('taker', 'service_manager', 'taker_p2p')
REPLICAS = {'Orderbook': Orderbook}


class RemoteRuntime:
    remote = True

    def __init__(self, url):
        self.url = url
        self.specs = {}
        self.mirrors = {}
        self.replicas = {}      # path -> local copy of a replica object
        self.taker = self.service_manager = self.taker_p2p = None
        self._paths = {}        # (owner, attr) -> path
        self._tables = {}       # model class name -> table path
        self._pending = {}      # req -> future of the final reply
        self._ids = itertools.count(1)
        self._handles = {}      # callable or object -> id, for the whole connection
        self._targets = {}      # id -> callable or object
        self._callbacks = {}    # cb n -> task running it, so the daemon can cancel it
        self._queue = asyncio.Queue()
        self._closed = None     # ConnectionError once the socket is gone
        self._session = self._ws = None
        self._tasks = []

    async def connect(self):
        if models.db.database != ':memory:':
            raise RuntimeError("Set SATKAS_DB_PATH=':memory:' before importing satkas: "
                               "the daemon's rows would be written into this database file")
        self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(self.url, max_msg_size=0)
        snapshot = json.loads((await self._ws.receive()).data)
        if snapshot.get('type') != 'snapshot':
            raise ConnectionError(f'{self.url} did not send a snapshot')
        self.specs, self.mirrors = snapshot['specs'], snapshot['mirrors']
        # A replica's attr is its class name; the owner holds it under the path's last segment.
        self._paths = {(s['owner'], path.rsplit('/', 1)[1] if s['kind'] == 'replica' else s['attr']): path
                       for path, s in self.specs.items()}
        self.replicas = {}
        for path, rows in snapshot.get('replicas', {}).items():
            self.replicas[path] = REPLICAS[self.specs[path]['attr']]()
            self.replicas[path].load(rows)
        for path, rows in snapshot.get('db', {}).items():
            self._apply_rows(path, rows, [])
        self._tables = {s['attr']: path for path, s in self.specs.items() if s['kind'] == 'table'}
        models.db_write_hook = self._forward_save
        self.taker, self.service_manager, self.taker_p2p = (Proxy(self, f'/{r}') for r in ROOTS)
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._write())]

    def _apply_rows(self, path, rows, deleted):
        spec = self.specs[path]
        model = getattr(models, spec['attr'])
        key = getattr(model, spec['table']['key'])
        with models.db.atomic():
            for row in rows:
                # A row saved here before the daemon assigned its id.
                model.delete().where((key == row[key.name]) & (model.id != row['id'])).execute()
                model.insert(row).on_conflict_replace().execute()
            if deleted:
                model.delete().where(model.id.in_(deleted)).execute()

    def _forward_save(self, instance, only):
        path = self._tables.get(type(instance).__name__)
        if path is None:
            return
        table = self.specs[path]['table']
        names = [getattr(f, 'name', f) for f in only] if only else table['writable']
        self.fire(f'{path}/write', (), {'key': getattr(instance, table['key']),
                                         'fields': {name: getattr(instance, name) for name in names}})

    async def start_services(self):
        pass  # the daemon owns the service lifecycle

    def start_taker(self):
        pass

    def stop(self):
        if models.db_write_hook == self._forward_save:
            models.db_write_hook = None
        self._closed = ConnectionError(f'The connection to the daemon at {self.url} is closed')
        for task in self._tasks:
            task.cancel()
        if self._session is not None:
            asyncio.ensure_future(self._session.close())

    def send(self, path, args, kwargs):
        if self._closed is not None:
            raise self._closed
        req = next(self._ids)
        args = [self._ref(a) for a in args]
        kwargs = {k: self._ref(v) for k, v in kwargs.items()}
        self._queue.put_nowait(encode({'req': req, 'path': path, 'args': args, 'kwargs': kwargs}))
        self._pending[req] = asyncio.get_running_loop().create_future()
        return req

    def _ref(self, value):
        """A callable or SwapInteraction argument as a handle the daemon calls back."""
        is_object = isinstance(value, SwapInteraction)
        if not (is_object or callable(value)):
            return value
        if value not in self._handles:
            self._handles[value] = len(self._handles) + 1
            self._targets[self._handles[value]] = value
        handle = self._handles[value]
        if not is_object:
            return {'$cb': handle}
        methods = {name: 'async' if inspect.iscoroutinefunction(fn) else 'sync'
                   for name, fn in inspect.getmembers(type(value), callable) if not name.startswith('_')}
        attrs = {}
        for name, attr in vars(value).items():
            if name.startswith('_') or callable(attr):
                continue
            try:
                encode(attr)
            except (TypeError, ValueError):
                continue
            attrs[name] = attr
        return {'$obj': handle, 'base': 'SwapInteraction', 'attrs': attrs, 'methods': methods}

    async def _run_callback(self, frame):
        n = frame['cb']
        try:
            target = self._targets[frame['target']]
            fn = getattr(target, frame['method']) if frame.get('method') else target
            args = frame.get('args') or []
            if frame.get('as') == 'SwapEvent':
                args = [SwapEvent(**args[0])]
            result = fn(*args, **(frame.get('kwargs') or {}))
            if inspect.isawaitable(result):
                result = await result
            reply = {'cb_reply': n, 'result': result}
        except asyncio.CancelledError:
            reply = {'cb_reply': n, 'cancelled': True}
        except Exception as e:
            logger.warning(f"Callback {frame.get('method') or frame.get('target')} raised {e!r}")
            reply = {'cb_reply': n, 'error': error_frame(e)}
        finally:
            self._callbacks.pop(n, None)
        if not frame.get('wait') or self._closed is not None:
            return
        try:
            text = encode(reply)
        except (TypeError, ValueError) as e:
            text = encode({'cb_reply': n, 'error': error_frame(e)})
        self._queue.put_nowait(text)

    async def call(self, path, args, kwargs):
        req = self.send(path, args, kwargs)
        try:
            frame = await self._pending[req]
        except asyncio.CancelledError:
            self._pending.pop(req, None)
            if self._closed is None:
                self._queue.put_nowait(encode({'cancel': req}))
            raise
        if 'error' in frame:
            raise error_from(frame['error'])
        if frame.get('cancelled'):
            raise asyncio.CancelledError()
        return frame.get('result')

    def fire(self, path, args, kwargs):
        req = self.send(path, args, kwargs)
        self._pending[req].add_done_callback(lambda fut: self._log_fire(path, fut))

    @staticmethod
    def _log_fire(path, fut):
        if fut.cancelled():
            return
        error = fut.exception() or fut.result().get('error')
        if error:
            logger.error(f"{path} failed on the daemon: {error}")

    async def _write(self):
        while True:
            text = await self._queue.get()
            await self._ws.send_str(text)

    async def _read(self):
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                frame = json.loads(msg.data)
                if frame.get('type') == 'mirror':
                    self.mirrors.update(frame['values'])
                elif frame.get('type') == 'replica':
                    path, method = frame['path'], frame['method']
                    try:
                        if method in self.specs[path]['mutators']:
                            getattr(self.replicas[path], method)(*frame['args'], **frame['kwargs'])
                    except Exception:
                        logger.exception(f"Replaying {path}.{method} failed")
                elif frame.get('type') == 'db':
                    try:
                        self._apply_rows(frame['table'], frame['rows'], frame['deleted'])
                    except Exception:
                        logger.exception(f"Applying {frame.get('table')} rows failed")
                elif 'cb' in frame:
                    self._callbacks[frame['cb']] = asyncio.create_task(self._run_callback(frame))
                elif 'cb_cancel' in frame:
                    task = self._callbacks.get(frame['cb_cancel'])
                    if task is not None:
                        task.cancel()
                elif frame.get('cancel_refused'):
                    logger.warning(f"Daemon refused to cancel request {frame.get('req')}")
                else:
                    fut = self._pending.pop(frame.get('req'), None)
                    if fut is not None and not fut.done():
                        fut.set_result(frame)
                    elif frame.get('error'):
                        logger.error(f"Daemon error: {frame['error']}")
        finally:
            if self._closed is None:
                self._closed = ConnectionError(f'Lost the connection to the daemon at {self.url}')
                logger.error(str(self._closed))
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(self._closed)
            self._pending.clear()


class Proxy:
    """Remote stand-in for one core object; attributes come from the specs."""

    def __init__(self, remote, path):
        self._remote = remote
        self._path = path
        self._mounts = {}

    def __repr__(self):
        return f'<Proxy {self._path}>'

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        remote = self._remote
        path = remote._paths.get((self._path, name))
        if path is None:
            raise AttributeError(f'{self._path} has no remote member {name!r}')
        spec = remote.specs[path]
        kind = spec['kind']
        if kind == 'mount':
            if path not in self._mounts:
                self._mounts[path] = Proxy(remote, path)
            return self._mounts[path]
        if kind == 'mirror':
            if spec['is_property']:
                return remote.mirrors.get(path)
            return lambda: remote.mirrors.get(path)
        if kind == 'call':
            return lambda *args, **kwargs: remote.call(path, args, kwargs)
        if kind == 'replica':
            return remote.replicas[path]
        if kind in ('fire', 'observer'):
            return lambda *args, **kwargs: remote.fire(path, args, kwargs)
        raise AttributeError(f'{path} ({kind}) is not available over the remote API yet')

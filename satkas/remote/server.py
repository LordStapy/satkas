"""Headless daemon: runs the core and serves @expose'd members over a websocket.

Frames, all JSON:
  client -> server  {"req", "path", "args", "kwargs"}   call or fire
                    {"cancel": req}
                    {"cb_reply": n, "result"} | {"cb_reply": n, "error"} | {"cb_reply": n, "cancelled": true}
  server -> client  {"type": "snapshot", "specs", "mirrors", "replicas", "db"}   once, on connect
                    {"type": "mirror", "values": {path: value}}  changed mirrors
                    {"type": "replica", "path", "method", "args", "kwargs"}  a mutator
                        call to replay on the client's copy of a replica object
                    {"type": "db", "table", "rows", "deleted"}  changed rows and deleted ids
                    {"req", "result"} | {"req", "error": {"type", "message"}}
                    {"req", "cancelled": true} | {"req", "cancel_refused": true}
                    {"cb": n, "target", "method", "as", "args", "kwargs", "wait"}
                    {"cb_cancel": n}

Arguments named in a spec's callbacks or objects may be references to
client-side values:
  {"$cb": id}   a callable. The server calls it with a "cb" frame; "wait" is
                true when the caller awaits the client's "cb_reply". "as" names
                the payload type ("SwapEvent") so the client can rebuild it.
  {"$obj": id, "base": "SwapInteraction", "attrs": {...}, "methods": {name: "async" | "sync"}}
                an object. Each method call is a "cb" frame with "method" set;
                async methods wait for the reply, sync ones return None.

Tables (/db/...) are replicated: "db" in the snapshot holds the rows matching
the table's filter, and every second the changes are pushed. A row that stops
matching is pushed once more in its final state; clients keep it. A field in
the table's "coarse" map is pushed alone only once the copy sent is older than
the given seconds. A client writes with a call to "<table>/write" and kwargs
{"key": natural key value, "fields": {name: value}}, limited to the table's
writable fields and filter.
"""

import asyncio
import datetime
import inspect
import itertools
import json
import logging
import os
import sys

from aiohttp import WSMsgType, web

from satkas.core import expose
from satkas.core.expose import REGISTRY
from satkas.core.swapper.swap_errors import InteractionRequired
from satkas.core.swapper.swap_interaction import SwapInteraction
from satkas.remote.wire import encode, error_frame, error_from

logger = logging.getLogger('remote_server')

ROOTS = ('taker', 'service_manager', 'taker_p2p')
CALLABLE_KINDS = ('call', 'fire', 'mirror', 'observer')
OBJECT_BASES = {'SwapInteraction': SwapInteraction}
MIRROR_INTERVAL_S = 0.5
TABLE_INTERVAL_S = 1


class Server:
    def __init__(self, runtime):
        self.runtime = runtime
        self.connections = set()
        self.mirrors = {}         # path -> last value sent, JSON-normalized
        self.tables = {}          # table path -> {id: row last sent}, rows still followed
        self._failed = set()      # mirror paths whose getter raised, logged once
        self._poll_tasks = []

    def start(self):
        self.flush_mirrors()
        self.flush_tables()
        self._poll_tasks = [asyncio.create_task(self._poll(MIRROR_INTERVAL_S, self.flush_mirrors)),
                            asyncio.create_task(self._poll(TABLE_INTERVAL_S, self.flush_tables))]
        expose._replicate_hook = self.push_replica

    async def stop(self):
        expose._replicate_hook = None
        for task in self._poll_tasks:
            task.cancel()
        for conn in list(self.connections):
            await conn.ws.close()

    def resolve(self, owner):
        root, *rest = owner.strip('/').split('/')
        if root not in ROOTS:
            raise LookupError(f'{owner} is not reachable')
        obj = getattr(self.runtime, root)
        for name in rest:
            obj = getattr(obj, name)
        return obj

    def lookup(self, path):
        spec = REGISTRY.get(path)
        if spec is None or spec.kind not in CALLABLE_KINDS:
            raise LookupError(f'{path} is not callable')
        return spec

    def read_mirror(self, spec):
        try:
            value = getattr(self.resolve(spec.owner), spec.attr)
            if callable(value):
                value = value()
            value = json.loads(encode(value))
        except Exception as e:
            if spec.path not in self._failed:
                self._failed.add(spec.path)
                logger.warning(f"Mirror {spec.path} failed: {e!r}")
            return None
        self._failed.discard(spec.path)
        return value

    def flush_mirrors(self):
        changed = {}
        for spec in REGISTRY.values():
            if spec.kind != 'mirror':
                continue
            value = self.read_mirror(spec)
            if spec.path not in self.mirrors or self.mirrors[spec.path] != value:
                self.mirrors[spec.path] = value
                changed[spec.path] = value
        if changed and self.connections:
            self.broadcast({'type': 'mirror', 'values': changed})

    def push_replica(self, spec, obj, method, args, kwargs):
        # Every instance of the class passes through here; only the exposed one is pushed.
        try:
            if obj is not self.resolve(spec.path):
                return
        except Exception:
            return
        if self.connections:
            self.flush_mirrors()
            self.broadcast({'type': 'replica', 'path': spec.path, 'method': method,
                            'args': list(args), 'kwargs': kwargs})

    def broadcast(self, frame):
        text = encode(frame)
        for conn in self.connections:
            conn.queue.put_nowait(text)

    async def _poll(self, interval, flush):
        while True:
            await asyncio.sleep(interval)
            try:
                flush()
            except Exception:
                logger.exception(f'{flush.__name__} failed')

    def flush_tables(self):
        for spec in REGISTRY.values():
            if spec.kind == 'table':
                rows, deleted = self.diff_table(spec)
                if (rows or deleted) and self.connections:
                    self.broadcast({'type': 'db', 'table': spec.path, 'rows': rows, 'deleted': deleted})

    def diff_table(self, spec):
        t = spec.table
        model = t['model']
        columns = [f for name, f in model._meta.fields.items() if name not in t['exclude']]
        query = model.select(*columns)
        if t['where'] is not None:
            query = query.where(t['where']())
        current = {row['id']: row for row in query.dicts()}
        sent = self.tables.setdefault(spec.path, {})
        left = [i for i in sent if i not in current]
        final = {row['id']: row for row in model.select(*columns).where(model.id.in_(left)).dicts()} if left else {}
        changed = []
        for i, row in {**current, **final}.items():
            if self._changed(t['coarse'], sent.get(i), row):
                sent[i] = row
                changed.append(row)
        deleted = [i for i in left if i not in final]
        for i in left:
            del sent[i]
        return changed, deleted

    @staticmethod
    def _changed(coarse, old, new):
        if old is None:
            return True
        fields = {name for name in new if new[name] != old.get(name)}
        if fields - coarse.keys():
            return True
        return any(old[name] is None or new[name] is None
                   or new[name] - old[name] > datetime.timedelta(seconds=coarse[name])
                   for name in fields)

    def write_table(self, spec, key, fields):
        t = spec.table
        model = t['model']
        if not t['writable']:
            raise PermissionError(f'{spec.path} is read-only')
        refused = set(fields) - set(t['writable'])
        if refused:
            raise PermissionError(f'{spec.path}: {sorted(refused)} are not writable')
        match = getattr(model, t['key']) == key
        # Raising inside atomic() rolls the write back.
        with model._meta.database.atomic():
            if not model.update(**fields).where(match).execute():
                if not t['insert']:
                    raise LookupError(f'{spec.path}: no row with {t["key"]} {key!r}')
                model.create(**{t['key']: key, **fields})
            if t['where'] is not None and not model.select().where(match & t['where']()).exists():
                raise PermissionError(f'{spec.path}: {key!r} is outside what clients may write')
        self.flush_tables()

    def snapshot(self):
        specs = {
            path: {
                'owner': s.owner, 'attr': s.attr, 'kind': s.kind, 'is_async': s.is_async,
                'is_property': s.is_property, 'callbacks': s.callbacks, 'objects': s.objects, 'members': s.members,
                'mutators': s.mutators,
                'table': {k: v for k, v in s.table.items() if k in ('key', 'writable', 'insert', 'exclude')},
            }
            for path, s in REGISTRY.items()
        }
        replicas = {path: self.resolve(path).dump() for path, s in REGISTRY.items() if s.kind == 'replica'}
        db = {path: list(rows.values()) for path, rows in self.tables.items()}
        return {'type': 'snapshot', 'specs': specs, 'mirrors': self.mirrors, 'replicas': replicas, 'db': db}

    async def handle_ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        conn = Connection(self, ws)
        self.flush_mirrors()
        self.flush_tables()
        conn.send(self.snapshot())
        self.connections.add(conn)
        logger.info(f"Client connected ({len(self.connections)} open)")
        try:
            await conn.run()
        finally:
            self.connections.discard(conn)
            logger.info(f"Client disconnected ({len(self.connections)} open)")
        return ws


class Connection:
    def __init__(self, server, ws):
        self.server = server
        self.ws = ws
        self.queue = asyncio.Queue()
        self.tasks = {}     # req -> (task, spec)
        self.closed = False
        self.cb_ids = itertools.count(1)
        self.waiting = {}   # cb n -> future of the client's cb_reply
        self.stubs = {}     # ('$cb', id, wait) or ('$obj', id) -> server-side stand-in
        self.observed = set()  # (owner, stub) pairs to unregister on disconnect

    def send(self, frame):
        if self.closed:
            return
        try:
            text = encode(frame)
        except (TypeError, ValueError) as e:
            if 'req' not in frame:
                logger.error(f"Dropped a frame that cannot be encoded: {e}")
                return
            text = encode({'req': frame['req'], 'error': error_frame(e)})
        self.queue.put_nowait(text)

    async def run(self):
        writer = asyncio.create_task(self._write())
        try:
            async for msg in self.ws:
                if msg.type == WSMsgType.TEXT:
                    self._receive(msg.data)
        finally:
            writer.cancel()
            self._close()

    def _close(self):
        # Calls already running keep going: a swap started by a client must
        # not stop because the client went away. Their replies are dropped,
        # its callbacks return None and its interaction methods raise.
        self.closed = True
        for fut in self.waiting.values():
            if not fut.done():
                fut.set_exception(ConnectionError('remote client disconnected'))
        for owner, stub in self.observed:
            try:
                owner.unregister_observer(stub)
            except Exception as e:
                logger.warning(f"Could not unregister a client observer: {e!r}")

    async def _write(self):
        while True:
            text = await self.queue.get()
            try:
                await self.ws.send_str(text)
            except ConnectionError:
                return

    def _receive(self, text):
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError('a frame is a JSON object')
        except ValueError as e:
            self.send({'req': None, 'error': error_frame(e)})
            return
        if 'cb_reply' in data:
            fut = self.waiting.get(data['cb_reply'])
            if fut is not None and not fut.done():
                fut.set_result(data)
            return
        if 'cancel' in data:
            self._cancel(data['cancel'])
            return
        req = data.get('req')
        path = data.get('path') or ''
        table = REGISTRY.get(path.removesuffix('/write')) if path.endswith('/write') else None
        if table is not None and table.kind == 'table':
            try:
                self.server.write_table(table, *(data.get('args') or []), **(data.get('kwargs') or {}))
                self.send({'req': req, 'result': None})
            except Exception as e:
                logger.warning(f"{path} refused: {e!r}")
                self.send({'req': req, 'error': error_frame(e)})
            return
        try:
            spec = self.server.lookup(path)
        except LookupError as e:
            self.send({'req': req, 'error': error_frame(e)})
            return
        args, kwargs = data.get('args') or [], data.get('kwargs') or {}
        task = asyncio.create_task(self._call(req, spec, args, kwargs))
        self.tasks[req] = (task, spec)

    async def _call(self, req, spec, args, kwargs):
        try:
            owner = self.server.resolve(spec.owner)
            value = getattr(owner, spec.attr)
            if callable(value):
                bound = inspect.signature(value).bind(*args, **kwargs)
                for name, arg in bound.arguments.items():
                    bound.arguments[name] = self._unref(spec, owner, name, arg)
                value = value(*bound.args, **bound.kwargs)
                if spec.is_async:
                    value = await value
            reply = {'req': req, 'result': value}
        except asyncio.CancelledError:
            reply = {'req': req, 'cancelled': True}
        except Exception as e:
            logger.warning(f"{spec.path} raised {e!r}")
            reply = {'req': req, 'error': error_frame(e)}
        finally:
            self.tasks.pop(req, None)
        self.server.flush_mirrors()
        self.send(reply)

    def _cancel(self, req):
        entry = self.tasks.get(req)
        if entry is None:
            return
        task, spec = entry
        if spec.cancel_if:
            try:
                allowed = getattr(self.server.resolve(spec.owner), spec.cancel_if)()
            except Exception as e:
                logger.warning(f"{spec.cancel_if} raised {e!r}; refusing the cancel")
                allowed = False
            if not allowed:
                logger.warning(f"Refused to cancel {spec.path} (req {req}): {spec.cancel_if} is false")
                self.send({'req': req, 'cancel_refused': True})
                return
        task.cancel()

    def _unref(self, spec, owner, name, value):
        """Swap a {"$cb"} or {"$obj"} argument for its server-side stand-in."""
        if not isinstance(value, dict):
            return value
        if '$cb' in value:
            if name not in spec.callbacks:
                raise TypeError(f'{spec.path}: {name!r} does not take a callback')
            wait = spec.kind != 'observer'
            key = ('$cb', value['$cb'], wait)
            if key not in self.stubs:
                self.stubs[key] = self._callback(value['$cb'], wait, spec.callbacks[name])
            if not wait:
                self.observed.add((owner, self.stubs[key]))
            return self.stubs[key]
        if '$obj' in value:
            base = spec.objects.get(name)
            if base is None or value.get('base') != base:
                raise TypeError(f'{spec.path}: {name!r} does not take a {value.get("base")} object')
            key = ('$obj', value['$obj'])
            if key not in self.stubs:
                self.stubs[key] = self._object(value, base)
            return self.stubs[key]
        return value

    def _callback(self, target, wait, payload_type):
        if not wait:
            return lambda *args: self.notify(target, args)

        async def callback(*args):
            try:
                return await self.ask(target, args, payload_type=payload_type)
            except ConnectionError:
                return None
        return callback

    def _object(self, ref, base):
        def method(name, is_async):
            if not is_async:
                return lambda _self, *args, **kwargs: self.notify(ref['$obj'], args, kwargs, name)

            async def call(_self, *args, **kwargs):
                try:
                    return await self.ask(ref['$obj'], args, kwargs, name)
                except ConnectionError:
                    raise InteractionRequired('remote client disconnected')
            return call

        members = {name: method(name, how == 'async')
                   for name, how in (ref.get('methods') or {}).items() if not name.startswith('_')}
        obj = type(f'Remote{base}', (OBJECT_BASES[base],), members)()
        obj.__dict__.update({k: v for k, v in (ref.get('attrs') or {}).items() if k not in members})
        return obj

    def notify(self, target, args, kwargs=None, method=None):
        """Run a client-side callable without waiting for it."""
        if self.closed:
            return None
        self.server.flush_mirrors()
        self.send({'cb': next(self.cb_ids), 'target': target, 'method': method,
                   'args': list(args), 'kwargs': kwargs or {}, 'wait': False})
        return None

    async def ask(self, target, args, kwargs=None, method=None, payload_type=None):
        """Run a client-side callable and return its result, or raise its error."""
        if self.closed:
            raise ConnectionError('remote client disconnected')
        n = next(self.cb_ids)
        fut = self.waiting[n] = asyncio.get_running_loop().create_future()
        self.server.flush_mirrors()
        self.send({'cb': n, 'target': target, 'method': method, 'as': payload_type,
                   'args': list(args), 'kwargs': kwargs or {}, 'wait': True})
        try:
            frame = await fut
        except asyncio.CancelledError:
            self.send({'cb_cancel': n})
            raise
        finally:
            self.waiting.pop(n, None)
        if 'error' in frame:
            raise error_from(frame['error'])
        if frame.get('cancelled'):
            raise asyncio.CancelledError()
        return frame.get('result')


async def health(_request):
    return web.json_response({'ok': True})


def main():
    from satkas.core.db.models import Setting
    if not Setting.get_value('db_initialized', False):
        sys.exit('Run `satkas` once and complete the setup wizard first.')

    from satkas.runtime import Runtime
    runtime = Runtime()
    server = Server(runtime)

    async def on_startup(_app):
        await runtime.start_services()
        runtime.start_taker()
        server.start()
        logger.info('Daemon ready')

    async def on_cleanup(_app):
        await server.stop()
        runtime.stop()

    app = web.Application()
    app.router.add_get('/health', health)
    app.router.add_get('/ws', server.handle_ws)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host='127.0.0.1', port=int(os.getenv('SATKAS_API_PORT', 8765)))

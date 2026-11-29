
import asyncio
import datetime
import json
import os
import time
import logging
import itertools

from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError
from python_socks.async_.asyncio import Proxy

from satkas.core.db.models import P2PNode
from satkas.core.expose import expose
from satkas.core.p2p.orderbook import SIDES, Orderbook
from satkas.core.services.tor_service import TorService

logger = logging.getLogger('p2p_node')
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)

_DEFAULT_SEED_NODES = "exlg6u3252bnzit7mgia3tpb2yctafmo3wbev72pwmxeqg7jiywsx2yd.onion:48888," \
                      "mgipaoe5skumwnaiep6upojid6pk5xqupya7jcen22uhgaje2yty7mqd.onion:48889," \
                      "zca474adco66rxxg4ctt5apwwqcoljc6tpww5vjb3z3uvygireblesyd.onion:48890" 


class NodeConnection(asyncio.Protocol):
    node = None
    transport = None
    peername = None
    rport = None
    lport = None

    def __init__(self, node):
        self.node = node
        self.buffer = ''
        self.buffer_at = 0

    def connection_made(self, transport) -> None:
        peername = transport.get_extra_info('peername')
        self.transport = transport
        self.peername = peername
        self.rport = peername[1]
        self.lport = transport.get_extra_info('sockname')[1]
        logger.debug(f"{self.node.__class__.__name__}[{self.lport}] - Connection established with {peername}")
        self.node.connected_peers[transport] = transport

    def data_received(self, data: bytes) -> None:
        try:
            text = data.decode().strip()
        except UnicodeDecodeError:
            self.transport.close()
            return
        now = time.monotonic()
        if self.buffer and now - self.buffer_at > 30:  # stalled incomplete JSON
            self.buffer = ''
        for line in text.split('\n'):
            line = self.buffer + line
            if len(line) > 256 * 1024:  # 256 KiB
                self.buffer = ''
                self.transport.close()
                return
            try:
                json.loads(line)
            except json.JSONDecodeError:
                # Still our message (N-chunk split) → keep stitching. Else junk → drop.
                if line.startswith('{"type'):
                    if not self.buffer:
                        self.buffer_at = now  # first chunk only; TTL is not sliding
                    self.buffer = line
                else:
                    self.buffer = ''
                continue
            self.buffer = ''
            asyncio.create_task(self.node.read_message(self.transport, line))

    def connection_lost(self, exc: Exception | None) -> None:
        self.transport.close()
        self.node.handle_close_connection(self.transport)


class Node:
    def __init__(self, loop, swapnode=None, is_server=False, *args, **kwargs):
        # super().__init__(*args, **kwargs)
        self.transports = []
        self.known_peers = None
        self.connected_peers = {}
        self.outbound_peers = {}
        self.server = None
        self.is_server = is_server
        self.server_list = {}
        self.client_list = {}
        self.server_limit = int(os.getenv('P2P_SERVER_LIMIT', 3))
        self.loop = loop
        self.orderbook = Orderbook()
        self.swapnode = swapnode
        self.endpoint = None
        self._saved_peers = {}
        self._peer_query_at = 0.0
        self.short_pubkey = f"{self.swapnode.node_pubkey.hex()[:4]}..{self.swapnode.node_pubkey.hex()[-4:]}"
        logger.info(f"Initiated node with node_key {self.swapnode.node_pubkey.hex()}")

    def remember_peer(self, pubkey, role, payload=None):
        """Insert a peer once, and update only when an endpoint changes.

        Later pings with the same endpoints do not touch the row here.
        last_seen is refreshed on hello and from the ping handlers, and again when the server drops.
        """
        if not isinstance(pubkey, str) or pubkey == self.swapnode.node_pubkey.hex():
            return
        if not isinstance(payload, dict):
            payload = {}
        p2p = payload.get('p2p_endpoint') or None
        # swap_endpoint is often unset; the hidden service arrives as onion.
        swap = payload.get('swap_endpoint') or payload.get('onion') or None
        if self._saved_peers.get(pubkey) == (role, p2p, swap):
            return
        if role == 'client' and (self._saved_peers.get(pubkey) or (None,))[0] == 'server':
            return
        try:
            row = P2PNode.get_or_none(P2PNode.pubkey == pubkey)
            if row is not None and role == 'client' and row.role == 'server':
                self._saved_peers[pubkey] = ('server', row.p2p_endpoint, row.swap_endpoint)
                return
            seeds = {n.strip() for n in os.getenv('P2P_SEED_NODES', _DEFAULT_SEED_NODES).split(',') if n.strip()}
            if row is None:
                is_seed = bool(p2p) and p2p in seeds
                P2PNode.create(
                    pubkey=pubkey,
                    role=role,
                    p2p_endpoint=p2p,
                    swap_endpoint=swap,
                    source='seed' if is_seed else 'gossip',
                    is_seed=is_seed,
                    last_seen=datetime.datetime.now(),
                )
            else:
                if role == 'server' and row.role != 'server':
                    row.role = 'server'
                if p2p and p2p != row.p2p_endpoint:
                    row.p2p_endpoint = p2p
                    row.is_seed = p2p in seeds
                if swap and swap != row.swap_endpoint:
                    row.swap_endpoint = swap
                if row.dirty_fields:
                    row.save()
            self._saved_peers[pubkey] = (role, p2p, swap)
        except Exception:
            logger.exception('peer directory write failed')

    def note_server_seen(self, pubkey):
        if not isinstance(pubkey, str):
            return
        try:
            P2PNode.update(last_seen=datetime.datetime.now()).where(
                P2PNode.pubkey == pubkey
            ).execute()
        except Exception:
            logger.exception('peer directory last_seen failed')

    async def status_check(self, infinite_loop=False):
        # logger.debug('Inside status check')
        if infinite_loop:
            await asyncio.sleep(5)
        while True:
            connected_servers = {k: x for k, x in self.server_list.items() if x and x['transport']}
            logger.debug(f"{len(connected_servers)} connected servers out of {len(self.server_list)}")
            opened = 0
            if len(connected_servers) < self.server_limit:
                opened = await self.dial_stored_servers()
            if not connected_servers and not opened:
                await self.bootstrap_nodes()
            await self.maybe_query_peers()

            timeout_servers = {k: x for k, x in self.server_list.items() if
                               x and x['last_ping'] and x['last_ping'] < time.time() - 300}
            if timeout_servers:
                logger.debug(f"Removing {len(timeout_servers)} servers, no ping received in 5 minutes")
                for k, v in timeout_servers.items():
                    self.note_server_seen(k)
                    self.orderbook.drop_maker(k)
                    peer = v['transport'] if v and v['transport'] else None
                    if peer:
                        peer.close()
                    self.server_list.pop(k, None)
            # await self.render_orderbook()
            if not infinite_loop:
                break
            await asyncio.sleep(30)

    # async def check_new_peers(self):
    #     while len(self.transports):
    #         node_connection = self.transports.pop()
    #         try:
    #             transport = node_connection.transport
    #         except AttributeError:
    #             transport = node_connection
    #         if transport is None:
    #             return False
    #         peername = transport.get_extra_info('peername')
    #         self.connected_peers[peername] = transport

    async def read_message(self, *args, **kwargs):
        raise NotImplementedError(f"read_message must be defined in subclass")

    async def send_message(self, *args, **kwargs):
        raise NotImplementedError(f"send_message must be defined in subclass")

    # async def connect_to_peer(self, host, port):
    #     reader, writer = await asyncio.open_connection(host, port)
    #     peername = writer.get_extra_info('peername')
    #     self.outbound_peers[peername] = {'reader': reader, 'writer': writer}

    async def connect_to_peer(self, host, port):
        if f"{host}:{port}" == self.endpoint:
            return False
        sm = getattr(self.swapnode, 'sm', None)
        ts = sm.tor_service if sm else None
        proxy = Proxy.from_url(
            TorService.socks_url(getattr(ts, 'host', None), getattr(ts, 'port', None)),
            rdns=True,
        )
        logger.debug(f"Connecting to {host}, {port}")
        try:
            sock = await proxy.connect(dest_host=host, dest_port=port)
            node_connection = NodeConnection(self)
            transport, protocol = await self.loop.create_connection(lambda: node_connection, sock=sock)
        except (ProxyError, ProxyTimeoutError, ProxyConnectionError, OSError) as e:
            logger.error(f"Connect to {host}:{port} failed: {e}")
            return False
        except Exception as e:
            logger.error(e, exc_info=True)
            return False
        # print(transport, protocol)
        # peername = transport.get_extra_info('peername')
        self.outbound_peers[transport] = transport
        sent = await self.send_hello(transport)
        return sent is not False

    def handle_new_connection(self, *args, **kwargs):
        node_connection = NodeConnection(self)
        # self.transports.append(node_connection)
        return node_connection

    def handle_close_connection(self, peer):
        # del self.connected_peers[peername]
        try:
            to_remove = [(k, v) for k, v in self.connected_peers.items() if v == peer]
        except IndexError:
            to_remove = []
        for p in to_remove:
            del self.connected_peers[p[0]]
        try:
            for p in to_remove:
                del self.outbound_peers[p[0]]
        except KeyError:
            pass
        except IndexError:
            logger.error(f"handle_close_connection got Index error while deleting outbound peers: {to_remove}")
            pass

        if to_remove:
            key, transport = to_remove[0]
            if key in self.server_list.keys():
                self.note_server_seen(key)
                self.orderbook.drop_maker(key)
                del self.server_list[key]
            if key in self.client_list.keys():
                del self.client_list[key]
            logger.debug(f"[{self.short_pubkey}] Removed peer {key}")

    async def send_hello(self, transport):
        if self.__class__.__name__ == 'MakerNode':
            msg_type = 'server_hello'
            # this is probably bad codind, but I don't care, MakerNode subclass has the ping_message attribute
            payload = json.loads(self.ping_message)['payload']
        elif self.__class__.__name__ == 'TakerNode':
            msg_type = 'client_hello'
            payload = {}
        else:
            raise NotImplementedError('Wrong class type')

        pubkey = self.swapnode.node_pubkey
        signature = self.swapnode.sign_message(msg_type, payload, node_key=True)
        msg = json.dumps({
            'type': msg_type,
            'payload': payload,
            'pubkey': pubkey.hex(),
            'signature': signature.hex()
        })
        return await self.send_message(transport, msg)

    def note_dial(self, pubkey, ok):
        if not isinstance(pubkey, str):
            return
        try:
            if ok:
                P2PNode.update(fail_count=0).where(
                    (P2PNode.pubkey == pubkey) & (P2PNode.fail_count > 0)
                ).execute()
            else:
                P2PNode.update(fail_count=P2PNode.fail_count + 1).where(
                    P2PNode.pubkey == pubkey
                ).execute()
        except Exception:
            logger.exception('peer dial count failed')

    async def dial_stored_servers(self):
        """Open stored servers up to server_limit. Favourites, then fewer failures, then score."""
        me = self.swapnode.node_pubkey.hex()
        connected = {
            k for k, x in self.server_list.items()
            if isinstance(x, dict) and x.get('transport')
        }
        rows = P2PNode.select().where(
            (P2PNode.role == 'server')
            & (P2PNode.ignored == False)
            & P2PNode.p2p_endpoint.is_null(False)
            & (P2PNode.p2p_endpoint != '')
            & (P2PNode.pubkey != me)
        ).order_by(
            P2PNode.favourite.desc(),
            P2PNode.fail_count,
            P2PNode.score.desc(),
        )
        opened = 0
        for row in rows:
            if len(connected) >= self.server_limit:
                break
            if row.pubkey in connected:
                continue
            endpoint = row.p2p_endpoint
            if not endpoint or endpoint == self.endpoint or ':' not in endpoint:
                continue
            host, port_s = endpoint.rsplit(':', 1)
            try:
                port = int(port_s)
            except ValueError:
                continue
            logger.debug(f"[{self.short_pubkey}] - Connecting to stored {row.pubkey[:4]}..")
            if not await self.connect_to_peer(host, port):
                self.note_dial(row.pubkey, False)
                continue
            opened += 1
            connected.add(row.pubkey)
        return opened

    async def bootstrap_nodes(self):
        seed_nodes = os.getenv('P2P_SEED_NODES', _DEFAULT_SEED_NODES)
        if seed_nodes:
            tasks = []
            for node in seed_nodes.split(','):
                host, port = node.split(':')
                tasks.append(self.connect_to_peer(host, int(port)))
            await asyncio.gather(*tasks)

    async def maybe_query_peers(self):
        """Ask connected makers for peers when the directory is under server_limit + 2.

        One round, then at least an hour before another. No connections means no
        cooldown, so the first successful session can still ask.
        """
        if time.monotonic() < self._peer_query_at:
            return
        n = P2PNode.select().where(
            (P2PNode.role == 'server')
            & (P2PNode.ignored == False)
            & (P2PNode.source.in_(('seed', 'gossip')))
            & P2PNode.p2p_endpoint.is_null(False)
            & (P2PNode.p2p_endpoint != '')
        ).count()
        if n >= self.server_limit + 2:
            return
        transports = []
        for entry in self.server_list.values():
            if not isinstance(entry, dict):
                continue
            transport = entry.get('transport')
            if transport is not None and transport not in transports:
                transports.append(transport)
        if not transports:
            return
        pubkey = self.swapnode.node_pubkey
        payload = {}
        msg = json.dumps({
            'type': 'get_peers',
            'payload': payload,
            'pubkey': pubkey.hex(),
            'signature': self.swapnode.sign_message('get_peers', payload, node_key=True).hex(),
        })
        for transport in transports:
            await self.send_message(transport, msg)
        self._peer_query_at = time.monotonic() + 3600

    @expose('/taker_p2p/online_makers', mirror=True)
    def online_makers(self):
        """{pubkey: swap endpoint} of servers still in server_list.

        The endpoint is None for an ignored server or one that announced none,
        so the keys are every online server and the values the usable makers.
        """
        ignored = {
            row.pubkey
            for row in P2PNode.select().where(P2PNode.ignored == True)
        }
        hosts = {}
        for pubkey, entry in self.server_list.items():
            if not isinstance(entry, dict):
                continue
            payload = entry.get('payload') or {}
            swap = None
            if isinstance(payload, dict) and pubkey not in ignored:
                swap = payload.get('swap_endpoint') or payload.get('onion') or None
            hosts[pubkey] = swap
        return hosts

    async def reply_get_peers(self, transport):
        peers = {}
        if self.__class__.__name__ != 'TakerNode':
            now = time.time()
            me = self.swapnode.node_pubkey.hex()
            online = []
            for pubkey, entry in self.server_list.items():
                if not isinstance(pubkey, str) or pubkey == me or not isinstance(entry, dict):
                    continue
                last = entry.get('last_ping') or 0
                if last and last < now - 300:
                    continue
                online.append(pubkey)
            rows = {
                row.pubkey: row
                for row in P2PNode.select().where(P2PNode.pubkey.in_(online))
            } if online else {}
            for pubkey in online:
                row = rows.get(pubkey)
                if row is not None and row.source not in ('seed', 'gossip'):
                    continue
                payload = (self.server_list[pubkey].get('payload') or {})
                endpoint = payload.get('p2p_endpoint') or None
                if not endpoint and row is not None:
                    endpoint = row.p2p_endpoint or row.clearnet_p2p_endpoint
                if endpoint:
                    peers[pubkey] = endpoint
        pubkey = self.swapnode.node_pubkey
        payload = {'peers': peers}
        msg = json.dumps({
            'type': 'peers',
            'payload': payload,
            'pubkey': pubkey.hex(),
            'signature': self.swapnode.sign_message('peers', payload, node_key=True).hex(),
        })
        await self.send_message(transport, msg)

    def accept_peers(self, data):
        peers = (data.get('payload') or {}).get('peers') if isinstance(data.get('payload'), dict) else None
        if not isinstance(peers, dict):
            return
        me = self.swapnode.node_pubkey.hex()
        for pubkey, endpoint in peers.items():
            if not isinstance(pubkey, str) or pubkey == me:
                continue
            if not isinstance(endpoint, str) or ':' not in endpoint:
                continue
            self.remember_peer(pubkey, 'server', {'p2p_endpoint': endpoint})

    def apply_offers(self, pubkey, payload):
        if not isinstance(pubkey, str) or pubkey == self.swapnode.node_pubkey.hex():
            return
        if not isinstance(payload, dict) or not any(side in payload for side in SIDES):
            return
        endpoint = payload.get('swap_endpoint') or payload.get('onion')
        self.orderbook.replace_maker(pubkey, endpoint, payload)

    async def render_orderbook(self, return_bidask=False):
        bids, asks = self.orderbook.levels('off-chain')

        def cell(level):
            return f"{level.p2p_price:>6d} {level.max_amount} ({level.min_amount})"

        bid_rows = [cell(level) for level in bids]
        ask_rows = [cell(level) for level in asks]
        if return_bidask:
            return bid_rows, ask_rows
        for bid, ask in itertools.zip_longest(bid_rows, ask_rows, fillvalue=''):
            print(f"{bid:<24} | {ask}")

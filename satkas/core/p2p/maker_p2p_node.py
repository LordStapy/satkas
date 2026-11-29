
import asyncio
import os
import time
import json
import logging

try:
    from satkas.core.p2p.p2p_node import Node
except ImportError:
    from .p2p_node import Node


logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)


class MakerNode(Node):
    def __init__(self, *args, endpoint=None, p2p_port=48888, **kwargs):
        super().__init__(*args, **kwargs)
        self.ping_message = None
        self.offers = {side: {} for side in ('sat2kas', 'kas2sat', 'btc2kas', 'kas2btc')}
        self.p2p_port = p2p_port
        self.tor_controller = None
        self.stopped = False
        self._running = False
        self._done = asyncio.Event()

    async def start(self):
        ping_count = 0
        status_count = 0
        self.stopped = False
        self._running = True
        self._done.clear()
        await self.update_ping_msg()
        await self.swapnode.init_server(start_hidden_service=False)
        self.swapnode.init_hidden_service(extra_port=(self.p2p_port, self.p2p_port))
        maker_task = self.loop.create_task(self.swapnode.start(init_server=False))
        while self.swapnode.hidden_service is None:
            await asyncio.sleep(0.1)
        self.endpoint = f"{self.swapnode.hidden_service}:{self.p2p_port}"

        server = await self.loop.create_server(
            self.handle_new_connection, 'localhost', self.p2p_port,
        )
        await self.status_check()

        try:
            while not self.stopped:
                if status_count == 30:
                    await self.status_check()
                    status_count = 0

                if any(
                    {k: (v[1], v[2]) for k, v in self.swapnode.price_offers[side].items()}
                    != {k: (v[1], v[2]) for k, v in self.offers[side].items()}
                    for side in self.offers
                ):
                    await self.update_ping_msg()
                    await self.broadcast_message(self.ping_message)
                    ping_count = 0
                    status_count += 1
                elif ping_count == 60:
                    await self.update_ping_msg()
                    await self.broadcast_message(self.ping_message)
                    ping_count = 0
                    status_count += 1
                else:
                    ping_count += 1
                    status_count += 1

                await asyncio.sleep(1)
        except KeyboardInterrupt:
            logger.info('Stopping p2p server')
        finally:
            try:
                msg_type = 'server_goodbye'
                payload = {'ts': time.time()}
                pubkey = self.swapnode.node_pubkey.hex()
                await self.broadcast_message(json.dumps({
                    'type': msg_type,
                    'payload': payload,
                    'pubkey': pubkey,
                    'signature': self.swapnode.sign_message(msg_type, payload, node_key=True).hex(),
                }))
                await asyncio.sleep(0)  # flush writes before the onion drops
                maker_task.cancel()
                await asyncio.wait({maker_task})
                server.close()
                await server.wait_closed()
            finally:
                self._done.set()
                self._running = False

    def close(self):
        self.stopped = True
        if not self._running:
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run_coroutine_threadsafe(self._done.wait(), self.loop)
        return asyncio.create_task(self._done.wait())

    async def read_message(self, transport, line):
        peer = transport
        if not line:
            return False
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            logger.error('Json decode error')
            logger.error(line)
            return False
        except Exception as e:
            logger.error(e, exc_info=True)
            return False
        try:
            remote_pubkey = data['pubkey']
        except TypeError:
            logger.error('Pubkey error reading message')
            return False

        if not self.swapnode.verify_signature(data):
            return False

        logger.debug(f"[{self.short_pubkey}] Received {data['type']} from {remote_pubkey[:4]}.. via fd={peer._sock_fd}")

        await self.handle_incoming_message(data, remote_pubkey, peer)

    async def handle_incoming_message(self, data, remote_pubkey, peer):
        if data['type'] == 'client_hello':
            await self.handle_client_hello(data, remote_pubkey, peer)

        elif data['type'] == 'server_hello':
            await self.handle_server_hello(data, remote_pubkey, peer)

        elif data['type'] == 'server_ping':
            await self.handle_server_ping(data, remote_pubkey, peer)

        elif data['type'] == 'server_goodbye':
            await self.handle_server_goodbye(data, remote_pubkey, peer)

        elif data['type'] == 'get_peers':
            await self.reply_get_peers(peer)

        elif data['type'] == 'peers':
            self.accept_peers(data)

    async def handle_client_hello(self, data, remote_pubkey, peer):
        if peer not in self.connected_peers and peer in self.connected_peers.values():
            return
        if peer is None:
            logger.error(f"Error: {remote_pubkey} peer is None")
            # await asyncio.sleep(1)
        self.remember_peer(remote_pubkey, 'client')
        self.client_list[remote_pubkey] = peer
        del self.connected_peers[peer]
        self.connected_peers[remote_pubkey] = peer
        await self.send_hello(peer)

    async def handle_server_hello(self, data, remote_pubkey, peer):
        payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
        ts = payload.get('ts')
        if peer not in self.connected_peers and peer in self.connected_peers.values():
            return
        if not isinstance(ts, (int, float)) or ts < time.time() - 60:
            return
        self.remember_peer(remote_pubkey, 'server', data.get('payload'))
        self.apply_offers(remote_pubkey, data.get('payload'))
        self.note_dial(remote_pubkey, True)
        self.note_server_seen(remote_pubkey)
        if remote_pubkey not in self.server_list.keys():
            self.server_list[remote_pubkey] = {
                'transport': peer,
                'last_ping': ts,
                'payload': payload
            }
        elif self.server_list[remote_pubkey] is None:
            self.server_list[remote_pubkey] = {
                'transport': peer,
                'last_ping': ts,
                'payload': payload
            }

        elif self.server_list[remote_pubkey]['transport'] is None:
            self.server_list[remote_pubkey] = {
                'transport': peer,
                'last_ping': ts,
                'payload': payload
            }

        del self.connected_peers[peer]
        self.connected_peers[remote_pubkey] = peer
        logger.debug(f"Received server hello, peer is outbound: {peer in self.outbound_peers.values()}")
        if peer not in self.outbound_peers.values():
            logger.debug(f"Sending hello to {peer}")
            await self.send_hello(peer)
        else:
            self.outbound_peers.pop(peer, None)
            self.outbound_peers[remote_pubkey] = peer

    async def handle_server_ping(self, data, remote_pubkey, peer):
        payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
        ts = payload.get('ts')
        if not isinstance(ts, (int, float)) or ts < time.time() - 60:
            return False

        self.remember_peer(remote_pubkey, 'server', data.get('payload'))
        self.apply_offers(remote_pubkey, data.get('payload'))
        if remote_pubkey != self.swapnode.node_pubkey.hex():
            self.note_server_seen(remote_pubkey)
        if remote_pubkey not in self.server_list.keys() \
                and remote_pubkey != self.swapnode.node_pubkey.hex():
            logger.debug(f"[{self.short_pubkey}] Got server ping, adding node {remote_pubkey}")
            self.server_list[remote_pubkey] = {
                'transport': None,
                'last_ping': int(time.time()),
                'payload': data['payload']
            }

        stored = self.server_list.get(remote_pubkey)
        offer_changed = stored and any(
            stored['payload'].get(side) != data['payload'].get(side)
            for side in ('sat2kas', 'kas2sat', 'btc2kas', 'kas2btc')
        )
        broadcast_condition = stored and (
            stored['last_ping'] < time.time() - 30 or offer_changed
        )

        if broadcast_condition:
            # logger.debug(f"[{self.short_pubkey}] - broadcasting ping from {remote_pubkey[:4]}...")
            stored['last_ping'] = int(time.time())
            for side in ('sat2kas', 'kas2sat', 'btc2kas', 'kas2btc'):
                if side in data['payload']:
                    stored['payload'][side] = data['payload'][side]
            asyncio.create_task(self.broadcast_message(json.dumps(data), excluded_peers=[peer, remote_pubkey]))

    async def handle_server_goodbye(self, data, remote_pubkey, peer):
        payload = data.get('payload')
        ts = payload.get('ts') if isinstance(payload, dict) else None
        if not isinstance(ts, (int, float)) or ts < time.time() - 60:
            return False
        if remote_pubkey == self.swapnode.node_pubkey.hex():
            return False
        stored = self.server_list.get(remote_pubkey)
        if not isinstance(stored, dict):
            return False
        stored_payload = stored.get('payload')
        stored_ts = stored_payload.get('ts') if isinstance(stored_payload, dict) else 0
        if isinstance(stored_ts, (int, float)) and ts < stored_ts:
            return False
        self.note_server_seen(remote_pubkey)
        self.orderbook.drop_maker(remote_pubkey)
        self.server_list.pop(remote_pubkey, None)
        asyncio.create_task(self.broadcast_message(
            json.dumps(data), excluded_peers=[peer, remote_pubkey],
        ))

    async def update_ping_msg(self):
        msg_type = 'server_ping'
        swap_endpoint = self.swapnode.swap_endpoint or self.swapnode.hidden_service
        payload = {
            'p2p_endpoint': self.endpoint,
            'swap_endpoint': swap_endpoint,
            'onion': self.swapnode.hidden_service,
            'ts': time.time(),
            'features': {}
        }
        for side, book in self.swapnode.price_offers.items():
            self.offers[side] = book
            payload[side] = [
                {'price': int(k), 'min_amount': v[1], 'max_amount': v[2]}
                for k, v in book.items()
            ]
        self.orderbook.replace_maker(
            self.swapnode.node_pubkey.hex(), swap_endpoint, payload,
        )
        pubkey = self.swapnode.node_pubkey.hex()
        signature = self.swapnode.sign_message(msg_type, payload, node_key=True).hex()
        msg = {
            'type': msg_type,
            'payload': payload,
            'pubkey': pubkey,
            'signature': signature
        }
        self.ping_message = json.dumps(msg)
        # logger.debug(f"Ping msg: {self.ping_message}")

    async def broadcast_message(self, message='ping', excluded_peers=None):
        # logger.debug(f"Broadcasting msg: {message}")
        tasks = [self.send_message(transport, message)
                 for remote_pubkey, transport in self.connected_peers.items()
                 if (not (excluded_peers and (transport in excluded_peers or
                                              remote_pubkey in excluded_peers))
                     and isinstance(remote_pubkey, str))
                 ]
        res = await asyncio.gather(*tasks)

    async def send_message(self, transport, message):
        try:
            transport.write(message.encode().strip() + b'\n')
            # print(dir(transport))
        except ConnectionResetError:
            logger.debug(f"[{self.short_pubkey}] Peer {transport} disconnected")
            return False
        return True

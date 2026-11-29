
import json
import os
import time
import logging

try:
    from satkas.core.p2p.p2p_node import Node
except ImportError:
    from p2p_node import Node


logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)


class TakerNode(Node):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # self.loop.create_task(self.connect_to_peer2('localhost', 48888))

    async def read_message(self, transport, line):
        if not line:
            return False
        try:
            data = json.loads(line)
            short_pubkey = f"{data['pubkey'][:3]}...{data['pubkey'][-3:]}"
            payload = data.get('payload') if data.get('type') != 'server_ping' else data.get('payload').get('swap_endpoint')
            logger.debug(f"[{self.short_pubkey}] TakerNode.read_message: "
                         f"{data['type']}, {payload}, {short_pubkey}")

            remote_pubkey = data['pubkey']

            if not self.swapnode.verify_signature(data):
                return False

            await self.handle_incoming_message(data, remote_pubkey, transport)

        except json.JSONDecodeError:
            return False
        except Exception as e:
            logger.error(e)
            return False

    async def handle_incoming_message(self, data, remote_pubkey, peer):
        if data['type'] == 'client_hello':
            pass
        elif data['type'] == 'server_hello':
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
            self.outbound_peers.pop(peer, None)
            self.outbound_peers[remote_pubkey] = peer
        elif data['type'] == 'server_ping':
            payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
            ts = payload.get('ts')
            if not isinstance(ts, (int, float)) or ts < time.time() - 60:
                return
            stored = self.server_list.get(remote_pubkey)
            stored_payload = stored.get('payload') if isinstance(stored, dict) else None
            stored_ts = stored_payload.get('ts') if isinstance(stored_payload, dict) else 0
            if isinstance(stored_ts, (int, float)) and ts <= stored_ts:
                return
            self.remember_peer(remote_pubkey, 'server', data.get('payload'))
            self.apply_offers(remote_pubkey, data.get('payload'))
            if remote_pubkey not in self.server_list.keys():
                if remote_pubkey == self.swapnode.node_pubkey.hex():
                    return
                self.server_list[remote_pubkey] = {
                    'transport': None,
                    'last_ping': int(time.time()),
                    'payload': payload
                }
            else:
                self.server_list[remote_pubkey]['payload'] = payload
                self.server_list[remote_pubkey]['last_ping'] = int(time.time())
            self.note_server_seen(remote_pubkey)
        elif data['type'] == 'server_goodbye':
            payload = data.get('payload') if isinstance(data.get('payload'), dict) else {}
            ts = payload.get('ts')
            if not isinstance(ts, (int, float)) or ts < time.time() - 60:
                return
            if remote_pubkey == self.swapnode.node_pubkey.hex():
                return
            stored = self.server_list.get(remote_pubkey)
            if not isinstance(stored, dict):
                return
            stored_payload = stored.get('payload')
            stored_ts = stored_payload.get('ts') if isinstance(stored_payload, dict) else 0
            if isinstance(stored_ts, (int, float)) and ts < stored_ts:
                return
            self.note_server_seen(remote_pubkey)
            self.orderbook.drop_maker(remote_pubkey)
            self.server_list.pop(remote_pubkey, None)
        elif data['type'] == 'get_peers':
            await self.reply_get_peers(peer)
        elif data['type'] == 'peers':
            self.accept_peers(data)

    async def send_message(self, transport, message):
        try:
            transport.write(message.encode().strip() + b'\n')
        except Exception as e:
            logger.error(e)

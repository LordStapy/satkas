import asyncio
import hashlib
import os
import time
import logging

import grpc

from satkas.core.klib.ksign import sign_hash
from satkas.core.p2p import makers_pb2
from satkas.core.p2p.discovery_client import DiscoveryClient, SWAP_TYPE_DIRECTION
from satkas.core.p2p.maker_p2p_node import MakerNode
from satkas.core.p2p.orderbook import SIDES

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)

ONLINE_DOMAIN = b'makers-online/v1/online\0'
OFFLINE_DOMAIN = b'makers-online/v1/offline\0'
TTL_MS = 180_000          # the daemon refuses announcements that live longer
REFRESH_SECONDS = 60      # re-announce well before expiry (the maker's choice)
RETRY_SECONDS = 10        # after a failed publish (no peers yet, daemon down)
MAX_DIRECTIONS = 16       # the daemon's per-announcement limit
RATE_BURST = 3            # daemon rate limit per maker:
RATE_PERIOD = 10          # 3 messages at once, then one every 10 seconds


class DiscoveryMakerNode(MakerNode):
    """MakerNode that announces presence through a local p2p-market-discovery
    daemon: a signed MakerOnline (the swap directions served and the swap
    endpoint) refreshed before expiry, and a signed MakerOffline on stop.

    Prices and amounts never leave satkas: the announcement carries only which
    directions the maker serves and where takers reach it. Takers ask for a
    quote directly at the swap endpoint. Signing uses the satkas node key; the
    daemon only ever receives the signed bytes.
    """

    def __init__(self, *args, data_dir=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.discovery_node = DiscoveryClient(data_dir)
        self.sequence = 0
        self.published = None   # (directions tuple, swap_endpoint) last announced
        self.tokens = RATE_BURST
        self.tokens_at = time.monotonic()
        self._publishing = False
        self._published_offline = asyncio.Event()

    async def start(self):
        self.stopped = False
        self._publishing = True
        self._published_offline.clear()
        node_task = self.loop.create_task(self.swapnode.start())
        try:
            while self.swapnode.hidden_service is None:
                if node_task.done():
                    await node_task
                    return
                await asyncio.sleep(0.1)
            await self.discovery_node.log_status('[maker] ')
            await self.publish_loop()
        except KeyboardInterrupt:
            logger.info('Stopping p2p-market-discovery publisher')
        finally:
            try:
                await asyncio.wait_for(self.publish_offline(), RATE_PERIOD + 5)
            except asyncio.TimeoutError:
                logger.error('Offline not published, the announcement expires on its own')
            self.stopped = True
            node_task.cancel()
            await asyncio.wait({node_task})
            self._published_offline.set()
            self._publishing = False

    def close(self):
        self.stopped = True
        if not self._publishing:
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run_coroutine_threadsafe(self._published_offline.wait(), self.loop)
        return asyncio.create_task(self._published_offline.wait())

    async def publish_loop(self):
        refresh_at = 0
        while not self.stopped:
            snapshot = self.directions_snapshot()
            changed = snapshot != self.published
            if not snapshot[0]:
                # No direction to offer yet: nothing valid to announce.
                await asyncio.sleep(1)
                continue
            if (changed or time.monotonic() >= refresh_at) and self.take_token():
                ok = await self.publish(self.signed_online(snapshot), 'online')
                if ok:
                    self.published = snapshot
                refresh_at = time.monotonic() + (REFRESH_SECONDS if ok else RETRY_SECONDS)
            await asyncio.sleep(1)

    async def publish_offline(self):
        # The daemon stores an announcement even when no peer took it, so send
        # offline whenever anything was ever signed online.
        if not self.sequence:
            return
        while not self.take_token():
            await asyncio.sleep(1)
        if await self.publish(self.signed_offline(), 'offline'):
            self.published = None

    async def publish(self, envelope, kind):
        try:
            await self.discovery_node.publish_signed(envelope)
        except grpc.aio.AioRpcError as e:
            # FAILED_PRECONDITION: no peer on the makers topic yet.
            # INVALID_ARGUMENT: the message was refused.
            logger.error(f"[{self.short_pubkey}] Publish {kind} failed: "
                         f"{e.code().name}: {e.details()}")
            return False
        logger.debug(f"[{self.short_pubkey}] Published {kind} #{self.sequence}")
        return True

    def take_token(self):
        now = time.monotonic()
        self.tokens = min(RATE_BURST, self.tokens + (now - self.tokens_at) / RATE_PERIOD)
        self.tokens_at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True

    def directions_snapshot(self):
        """((from, to), ...) for every side the maker currently offers, and the
        swap endpoint. Order is stable so an unchanged book compares equal."""
        directions = []
        for side in SIDES:
            if self.swapnode.price_offers.get(side) and side in SWAP_TYPE_DIRECTION:
                directions.append(SWAP_TYPE_DIRECTION[side])
        if len(directions) > MAX_DIRECTIONS:
            directions = directions[:MAX_DIRECTIONS]
        endpoint = self.swapnode.swap_endpoint or self.swapnode.hidden_service
        return tuple(directions), endpoint

    def next_sequence(self, now_ms):
        # Strictly increasing per maker, even within one millisecond.
        self.sequence = max(now_ms, self.sequence + 1)
        return self.sequence

    def sign(self, domain, body):
        return sign_hash(hashlib.sha256(domain + body).digest(), self.swapnode.node_privkey)

    def signed_online(self, snapshot):
        directions, endpoint = snapshot
        now_ms = int(time.time() * 1000)
        online = makers_pb2.MakerOnline(
            version=1,
            key_type=makers_pb2.SECP256K1_SCHNORR,
            maker_pubkey=self.swapnode.node_pubkey,   # 32-byte x-only satkas node key
            created_at_ms=now_ms,
            expires_at_ms=now_ms + TTL_MS,
            sequence=self.next_sequence(now_ms),
            directions=[makers_pb2.SwapDirection(from_asset=f, to_asset=t) for f, t in directions],
            swap_endpoint=endpoint,
            features=[],
            trust_proofs=[],  # placeholder for a future proof of trust: empty for now
        )
        body = online.SerializeToString()
        signed = makers_pb2.Signed(body=body, signature=self.sign(ONLINE_DOMAIN, body))
        return makers_pb2.Envelope(online=signed).SerializeToString()

    def signed_offline(self):
        now_ms = int(time.time() * 1000)
        offline = makers_pb2.MakerOffline(
            version=1,
            key_type=makers_pb2.SECP256K1_SCHNORR,
            maker_pubkey=self.swapnode.node_pubkey,
            created_at_ms=now_ms,
            sequence=self.next_sequence(now_ms),  # greater than the last MakerOnline's
        )
        body = offline.SerializeToString()
        signed = makers_pb2.Signed(body=body, signature=self.sign(OFFLINE_DOMAIN, body))
        return makers_pb2.Envelope(offline=signed).SerializeToString()

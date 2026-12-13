import asyncio
import hashlib
import os
import time
import logging
from math import ceil, floor

import grpc

from satkas.core.klib.ksign import sign_hash
from satkas.core.p2p import offer_pb2
from satkas.core.p2p.maker_p2p_node import MakerNode
from satkas.core.p2p.offers_client import MARKET, OffersClient
from satkas.core.p2p.orderbook import SIDES

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)

BOOK_DOMAIN = b'p2p-offers/v1/book\0'
CANCEL_DOMAIN = b'p2p-offers/v1/cancel\0'
BOOK_TTL_MS = 180_000     # the daemon refuses books that live longer
REFRESH_SECONDS = 60      # republish an unchanged book
RETRY_SECONDS = 10        # after a failed publish (no peers yet, daemon down)
MAX_LEVELS = 32           # per side
RATE_BURST = 3            # daemon rate limit per maker and market:
RATE_PERIOD = 10          # 3 messages at once, then one every 10 seconds


class OffersMakerNode(MakerNode):
    """MakerNode that announces the maker's book through a local p2p-offers daemon.

    The book is signed here with the satkas node key; the daemon only gets the
    signed bytes. Replaces satkas P2P: no gossip, no extra onion port.
    """

    def __init__(self, *args, data_dir=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.offers_node = OffersClient(data_dir)
        self.sequence = 0
        self.published = None
        self.tokens = RATE_BURST
        self.tokens_at = time.monotonic()
        self._publishing = False
        self._published_cancel = asyncio.Event()

    async def start(self):
        self.stopped = False
        self._publishing = True
        self._published_cancel.clear()
        node_task = self.loop.create_task(self.swapnode.start())
        try:
            while self.swapnode.hidden_service is None:
                if node_task.done():
                    await node_task
                    return
                await asyncio.sleep(0.1)
            await self.offers_node.log_status('[maker] ')
            try:
                await self.offers_node.subscribe()
            except grpc.aio.AioRpcError as e:
                logger.error(f"Subscribe to {MARKET} failed: {e.code().name}: {e.details()}")
            await self.publish_loop()
        except KeyboardInterrupt:
            logger.info('Stopping p2p-offers publisher')
        finally:
            try:
                await asyncio.wait_for(self.publish_cancel(), RATE_PERIOD + 5)
            except asyncio.TimeoutError:
                logger.error('Cancel not published, the book expires on its own')
            self.stopped = True
            node_task.cancel()
            await asyncio.wait({node_task})
            self._published_cancel.set()
            self._publishing = False

    def close(self):
        self.stopped = True
        if not self._publishing:
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run_coroutine_threadsafe(self._published_cancel.wait(), self.loop)
        return asyncio.create_task(self._published_cancel.wait())

    async def publish_loop(self):
        refresh_at = 0
        while not self.stopped:
            changed = self.ladders_snapshot() != self.published
            if (changed or time.monotonic() >= refresh_at) and self.take_token():
                snapshot = self.ladders_snapshot()
                ok = await self.publish(self.signed_book(), 'book')
                if ok:
                    self.published = snapshot
                refresh_at = time.monotonic() + (REFRESH_SECONDS if ok else RETRY_SECONDS)
            await asyncio.sleep(1)

    async def publish_cancel(self):
        # The daemon stores a book even when no peer takes it, so cancel any book signed.
        if not self.sequence:
            return
        while not self.take_token():
            await asyncio.sleep(1)
        if await self.publish(self.signed_cancel(), 'cancel'):
            self.published = None

    async def publish(self, envelope, kind):
        try:
            await self.offers_node.publish(envelope)
        except grpc.aio.AioRpcError as e:
            # FAILED_PRECONDITION: no peer on the market yet. INVALID_ARGUMENT: refused.
            logger.error(f"[{self.short_pubkey}] Publish {kind} failed: {e.code().name}: {e.details()}")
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

    def ladders_snapshot(self):
        return {
            side: {k: (v[1], v[2]) for k, v in book.items()}
            for side, book in self.swapnode.price_offers.items()
        }

    def next_sequence(self, now_ms):
        # Strictly increasing per maker and market, even within one millisecond.
        self.sequence = max(now_ms, self.sequence + 1)
        return self.sequence

    def sign(self, domain, body):
        return sign_hash(hashlib.sha256(domain + body).digest(), self.swapnode.node_privkey)

    def book_sides(self):
        """price_offers as SideBooks: {p2p_price: (price, min_amount, max_amount)}
        becomes levels {price, min_amount, max_amount}, amounts rounded inwards."""
        sides = []
        for side in SIDES:
            levels = []
            for k, v in sorted(self.swapnode.price_offers.get(side, {}).items()):
                price, min_amount, max_amount = int(k), ceil(v[1]), floor(v[2])
                if price <= 0 or max_amount <= 0 or min_amount > max_amount:
                    logger.warning(f"Skipping {side} offer {k}: {v}")
                    continue
                levels.append(offer_pb2.PriceLevel(
                    price=price, min_amount=max(min_amount, 0), max_amount=max_amount,
                ))
            if len(levels) > MAX_LEVELS:
                logger.warning(f"{side} has {len(levels)} offers, publishing the first {MAX_LEVELS}")
                levels = levels[:MAX_LEVELS]
            if levels:
                sides.append(offer_pb2.SideBook(swap_type=side, levels=levels))
        return sides

    def signed_book(self):
        now_ms = int(time.time() * 1000)
        book = offer_pb2.MakerBook(
            version=1,
            key_type=offer_pb2.SECP256K1_SCHNORR,
            maker_pubkey=self.swapnode.node_pubkey,
            market=MARKET,
            created_at_ms=now_ms,
            expires_at_ms=now_ms + BOOK_TTL_MS,
            sequence=self.next_sequence(now_ms),
            sides=self.book_sides(),
            swap_endpoint=self.swapnode.swap_endpoint or self.swapnode.hidden_service,
        )
        body = book.SerializeToString()
        signed = offer_pb2.Signed(body=body, signature=self.sign(BOOK_DOMAIN, body))
        return offer_pb2.Envelope(book=signed).SerializeToString()

    def signed_cancel(self):
        now_ms = int(time.time() * 1000)
        cancel = offer_pb2.Cancel(
            version=1,
            key_type=offer_pb2.SECP256K1_SCHNORR,
            maker_pubkey=self.swapnode.node_pubkey,
            market=MARKET,
            created_at_ms=now_ms,
            sequence=self.next_sequence(now_ms),
        )
        body = cancel.SerializeToString()
        signed = offer_pb2.Signed(body=body, signature=self.sign(CANCEL_DOMAIN, body))
        return offer_pb2.Envelope(cancel=signed).SerializeToString()

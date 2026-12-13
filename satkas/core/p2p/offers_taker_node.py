import asyncio
import json
import os
import re
import logging

import grpc

from satkas.core.p2p import offer_pb2
from satkas.core.p2p.offers_client import MARKET, OffersClient
from satkas.core.p2p.orderbook import SIDES
from satkas.core.p2p.p2p_node import Node

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)

RECONNECT_MIN_SECONDS = 2
RECONNECT_MAX_SECONDS = 60
_ONION = re.compile(r'^(?:https?://)?([a-z2-7]{56}\.onion)(?::(\d{1,5}))?/*$')


def swap_endpoint(endpoint):
    """A book's swap endpoint as the taker can use it.

    Taker.ping_maker speaks to an onion only as a bare '<id>.onion' (port 80), so
    'http://<id>.onion' and ':80' are reduced to that, and an onion on another
    port is unusable (None). Other endpoints are kept as they are.
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None
    endpoint = endpoint.strip()
    match = _ONION.match(endpoint.lower())
    if match:
        return match.group(1) if match.group(2) in (None, '80') else None
    if '.onion' in endpoint.lower():
        return None
    return endpoint


class OffersTakerNode(Node):
    """TakerNode replacement fed by a local p2p-offers daemon.

    The daemon joins the network and checks every book's signature; this node
    keeps the orderbook and server_list in step with it, so online_makers() and
    the UI work as with satkas P2P. A maker is online while its book is live.
    """

    def __init__(self, *args, data_dir=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.offers_node = OffersClient(data_dir)

    async def status_check(self, infinite_loop=False):
        """Follow the daemon's book; with infinite_loop, reconnect whenever the stream ends."""
        delay = RECONNECT_MIN_SECONDS
        while True:
            try:
                await self.follow_book()
                delay = RECONNECT_MIN_SECONDS
            except grpc.aio.AioRpcError as e:
                logger.error(f"[{self.short_pubkey}] p2p-offers daemon: {e.code().name}: {e.details()}")
            except Exception as e:
                logger.error(e, exc_info=True)
            for pubkey in list(self.server_list):
                self.drop_book(pubkey)
            if not infinite_loop:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    async def follow_book(self):
        """Subscribe, open the event stream, load the current books, then apply every event.

        The stream opens before the books are read, so no change is missed in between.
        """
        await self.offers_node.subscribe()
        events = self.offers_node.events()
        try:
            await events.wait_for_connection()
            await self.offers_node.log_status('[taker] ')
            await self.load_books()
            async for event in events:
                kind = event.WhichOneof('kind')
                if kind in ('book_added', 'book_updated'):
                    self.apply_book(getattr(event, kind))
                elif kind == 'book_removed':  # cancelled, expired or evicted
                    self.drop_book(event.book_removed.maker_pubkey_hex.lower())
                elif kind == 'lagged':  # events were missed: read the whole book again
                    await self.load_books()
                elif kind == 'below_min_peers':
                    logger.debug(f"[{self.short_pubkey}] p2p-offers daemon has "
                                 f"{event.below_min_peers.connected} peers")
        finally:
            events.cancel()

    async def load_books(self):
        books = await self.offers_node.offers()
        live = {self.apply_book(book) for book in books}
        for pubkey in list(self.server_list):
            if pubkey not in live:
                self.drop_book(pubkey)

    def apply_book(self, stored):
        """A StoredBook to the orderbook, as a satkas server_ping. Returns the maker pubkey."""
        pubkey = stored.maker_pubkey_hex.lower()
        if stored.book.key_type != offer_pb2.SECP256K1_SCHNORR or pubkey == self.swapnode.node_pubkey.hex():
            return None
        try:
            payload = json.loads(stored.satkas_payload_json)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        endpoint = swap_endpoint(payload.get('swap_endpoint') or payload.get('onion'))
        if endpoint != (payload.get('swap_endpoint') or None):
            logger.debug(f"[{self.short_pubkey}] Maker {pubkey[:8]}.. endpoint "
                         f"{payload.get('swap_endpoint')!r} used as {endpoint!r}")
        payload['swap_endpoint'] = endpoint
        payload['onion'] = endpoint if endpoint and endpoint.endswith('.onion') else None
        if any(side in payload for side in SIDES):
            self.apply_offers(pubkey, payload)
        else:
            self.orderbook.drop_maker(pubkey)
        self.remember_peer(pubkey, 'server', payload)
        self.note_server_seen(pubkey)
        self.server_list[pubkey] = {
            'transport': None,
            'last_ping': stored.received_at_ms / 1000,
            'payload': payload,
        }
        return pubkey

    def drop_book(self, pubkey):
        if self.server_list.pop(pubkey, None) is not None:
            self.orderbook.drop_maker(pubkey)

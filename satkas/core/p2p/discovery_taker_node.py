import asyncio
import os
import re
import time
import logging

import grpc

from satkas.core.p2p.discovery_client import DiscoveryClient, DIRECTION_SWAP_TYPE
from satkas.core.p2p.p2p_node import Node

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)

RECONNECT_MIN_SECONDS = 2
RECONNECT_MAX_SECONDS = 60
POLL_SECONDS = int(os.getenv('P2P_DISCOVERY_POLL_SECONDS', 30))  # quote refresh period
QUOTE_TIMEOUT = int(os.getenv('P2P_DISCOVERY_QUOTE_TIMEOUT', 15))
QUOTE_CONCURRENCY = 8
_ONION = re.compile(r'^(?:https?://)?([a-z2-7]{56}\.onion)(?::(\d{1,5}))?/*$')


def swap_endpoint(endpoint):
    """A maker's swap endpoint as the taker can use it.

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


class DiscoveryTakerNode(Node):
    """TakerNode replacement fed by a local p2p-market-discovery daemon.

    The daemon joins the network and verifies every announcement; this node
    follows which makers are ONLINE and keeps server_list in step, so
    online_makers() and the UI work as with satkas P2P. The network carries no
    prices, so a background poller asks each online maker for its book directly
    at its swap endpoint and fills the orderbook from the answers.
    """

    def __init__(self, *args, data_dir=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.discovery_node = DiscoveryClient(data_dir)
        # pubkey -> {'endpoint': str|None, 'directions': [swap_type, ...]}
        self._makers = {}
        self._poll_task = None

    async def status_check(self, infinite_loop=False):
        """Follow the daemon's presence stream; with infinite_loop, reconnect
        whenever the stream ends."""
        delay = RECONNECT_MIN_SECONDS
        while True:
            try:
                await self.follow_presence()
                delay = RECONNECT_MIN_SECONDS
            except grpc.aio.AioRpcError as e:
                logger.error(f"[{self.short_pubkey}] p2p-market-discovery daemon: "
                             f"{e.code().name}: {e.details()}")
            except Exception as e:
                logger.error(e, exc_info=True)
            self._stop_poller()
            for pubkey in list(self.server_list):
                self.drop_maker(pubkey)
            self._makers.clear()
            if not infinite_loop:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    async def follow_presence(self):
        """Open the event stream, load the current online makers, then apply
        every event. The stream opens before the list is read, so no change is
        missed in between."""
        events = self.discovery_node.events()
        try:
            await events.wait_for_connection()
            await self.discovery_node.log_status('[taker] ')
            await self.load_makers()
            self._start_poller()
            async for event in events:
                kind = event.WhichOneof('kind')
                if kind in ('maker_online', 'maker_updated'):
                    self.apply_online(getattr(event, kind))
                elif kind == 'maker_offline':  # ANNOUNCED, EXPIRED, EVICTED, NO_LONGER_MATCHES
                    self.drop_maker(event.maker_offline.maker_pubkey_hex.lower())
                elif kind == 'lagged':  # fell behind: re-read the whole list
                    await self.load_makers()
                elif kind == 'below_min_peers':
                    logger.debug(f"[{self.short_pubkey}] discovery daemon has "
                                 f"{event.below_min_peers.connected} peers")
        finally:
            events.cancel()
            self._stop_poller()

    async def load_makers(self):
        makers = await self.discovery_node.online_makers()
        live = {self.apply_online(m) for m in makers}
        live.discard(None)
        for pubkey in list(self.server_list):
            if pubkey not in live:
                self.drop_maker(pubkey)

    def apply_online(self, online_maker):
        """Record a maker's presence (directions + endpoint). Returns its pubkey.

        Prices are not here; the poller fetches them. server_list carries a
        presence-only payload until the first quote round fills the sides.
        """
        pubkey = online_maker.maker_pubkey_hex.lower()
        ann = online_maker.announcement
        if pubkey == self.swapnode.node_pubkey.hex():
            return None
        endpoint = swap_endpoint(ann.swap_endpoint)
        directions = [
            DIRECTION_SWAP_TYPE[(d.from_asset, d.to_asset)]
            for d in ann.directions
            if (d.from_asset, d.to_asset) in DIRECTION_SWAP_TYPE
        ]
        if endpoint != (ann.swap_endpoint or None):
            logger.debug(f"[{self.short_pubkey}] Maker {pubkey[:8]}.. endpoint "
                         f"{ann.swap_endpoint!r} used as {endpoint!r}")
        self._makers[pubkey] = {'endpoint': endpoint, 'directions': directions}
        payload = {
            'swap_endpoint': endpoint,
            'onion': endpoint if endpoint and endpoint.endswith('.onion') else None,
        }
        existing = self.server_list.get(pubkey)
        if isinstance(existing, dict):
            # Keep any side prices the poller already stored; refresh presence.
            existing['payload'].update(payload)
            existing['last_ping'] = online_maker.received_at_ms / 1000
        else:
            self.server_list[pubkey] = {
                'transport': None,
                'last_ping': online_maker.received_at_ms / 1000,
                'payload': payload,
            }
        self.remember_peer(pubkey, 'server', payload)
        self.note_server_seen(pubkey)
        return pubkey

    def drop_maker(self, pubkey):
        self._makers.pop(pubkey, None)
        if self.server_list.pop(pubkey, None) is not None:
            self.orderbook.drop_maker(pubkey)

    # ---- quote poller ---------------------------------------------------------------------------

    def _start_poller(self):
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = self.loop.create_task(self.poll_loop())

    def _stop_poller(self):
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    async def poll_loop(self):
        """Every POLL_SECONDS, ask each online maker for its book directly."""
        semaphore = asyncio.Semaphore(QUOTE_CONCURRENCY)
        while True:
            targets = list(self._makers.items())
            if targets:
                await asyncio.gather(
                    *(self._guarded_quote(semaphore, pubkey, info) for pubkey, info in targets),
                    return_exceptions=True,
                )
            await asyncio.sleep(POLL_SECONDS)

    async def _guarded_quote(self, semaphore, pubkey, info):
        async with semaphore:
            await self.quote_maker(pubkey, info)

    async def quote_maker(self, pubkey, info):
        """Fetch one book per direction and refresh this maker's orderbook rows."""
        endpoint = info.get('endpoint')
        if not endpoint or pubkey not in self._makers:
            return
        payload = {
            'swap_endpoint': endpoint,
            'onion': endpoint if endpoint.endswith('.onion') else None,
        }
        for swap_type in info.get('directions', []):
            levels = await self._book_for(swap_type, endpoint)
            if levels:
                payload[swap_type] = levels
        if pubkey not in self._makers:
            return  # went offline while we were quoting
        self.apply_offers(pubkey, payload)
        entry = self.server_list.get(pubkey)
        if isinstance(entry, dict):
            entry['payload'] = payload
            entry['last_ping'] = time.time()

    async def _book_for(self, swap_type, endpoint):
        """query_price's book for one swap type as orderbook raw levels, or None."""
        try:
            result = await asyncio.wait_for(
                self.swapnode.query_price(swap_type, endpoint=endpoint), QUOTE_TIMEOUT,
            )
        except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001 - a maker is best-effort
            logger.debug(f"[{self.short_pubkey}] quote {swap_type} from "
                         f"{endpoint} failed: {e!r}")
            return None
        if not result or not result.get('ok'):
            return None
        offers = result.get('offers')
        if isinstance(offers, dict) and offers:
            levels = []
            for price, triple in offers.items():  # int_price -> (float_price, min, max)
                try:
                    levels.append({
                        'price': int(price),
                        'min_amount': int(triple[1]),
                        'max_amount': int(triple[2]),
                    })
                except (TypeError, ValueError, IndexError):
                    continue
            return levels or None
        # A maker that answered with a single matched level.
        try:
            if result.get('price') is not None:
                return [{
                    'price': int(result['price']),
                    'min_amount': int(result['min_amount']),
                    'max_amount': int(result['max_amount']),
                }]
        except (TypeError, ValueError, KeyError):
            pass
        return None

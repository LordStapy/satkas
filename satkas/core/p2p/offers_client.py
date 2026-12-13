import os
import logging

import grpc

from satkas.core.p2p import api_pb2, api_pb2_grpc

logger = logging.getLogger('offers_client')
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)

# satkas books travel on this p2p-offers market.
MARKET = 'KAS-BTC'


def p2p_network():
    """P2P_NETWORK: 'satkas' (default, satkas P2P over Tor) or 'offers' (a local p2p-offers daemon)."""
    network = os.getenv('P2P_NETWORK', 'satkas').strip().lower()
    if network not in ('satkas', 'offers'):
        logger.error(f"Unknown P2P_NETWORK {network!r}, using satkas")
        return 'satkas'
    return network


class OffersClient:
    """gRPC client of the local p2p-offers daemon (Unix socket <data_dir>/node.sock).

    Every call carries the cookie from <data_dir>/.cookie. The daemon writes a new
    one at each start, so it is read again for every call.
    """

    def __init__(self, data_dir=None):
        self.data_dir = os.path.abspath(os.path.expanduser(
            data_dir or os.getenv('P2P_OFFERS_DATA_DIR', '~/.p2p-offers')
        ))
        self.socket = os.getenv('P2P_OFFERS_SOCKET', os.path.join(self.data_dir, 'node.sock'))
        self._stub = None

    @property
    def stub(self):
        # Created on first use, inside the running event loop.
        if self._stub is None:
            channel = grpc.aio.insecure_channel(
                f"unix:{self.socket}",
                # Without it grpc-python sends the socket path as the HTTP/2 authority
                # and every call fails with INTERNAL: Stream removed.
                options=[('grpc.default_authority', 'localhost')],
            )
            self._stub = api_pb2_grpc.OfferNodeStub(channel)
        return self._stub

    def metadata(self):
        try:
            with open(os.path.join(self.data_dir, '.cookie')) as f:
                return [('authorization', f.read().strip())]
        except OSError:
            # Accepted by a daemon with [api] require_cookie = false.
            return []

    async def subscribe(self, market=MARKET):
        await self.stub.Subscribe(api_pb2.MarketRequest(market=market), metadata=self.metadata())

    async def publish(self, envelope):
        await self.stub.PublishSigned(api_pb2.PublishSignedRequest(envelope=envelope), metadata=self.metadata())

    async def offers(self, market=MARKET):
        response = await self.stub.Offers(api_pb2.OffersRequest(market=market), metadata=self.metadata())
        return response.books

    def events(self, market=MARKET):
        return self.stub.Events(api_pb2.EventsRequest(market=market), metadata=self.metadata())

    async def status(self):
        return await self.stub.Status(api_pb2.Empty(), metadata=self.metadata())

    async def log_status(self, prefix=''):
        try:
            status = await self.status()
        except grpc.aio.AioRpcError as e:
            logger.error(f"{prefix}p2p-offers daemon at {self.socket} unreachable: {e.code().name}: {e.details()}")
            return None
        mesh = {m.market: m.mesh_peers for m in status.mesh}
        logger.info(
            f"{prefix}p2p-offers daemon {status.peer_id[:12]}.. ({status.network_mode}), "
            f"{status.connected_peers} peers, {MARKET} mesh {mesh.get(MARKET, 0)}"
        )
        if status.network_mode != 'tor':
            logger.warning(f"{prefix}p2p-offers daemon is not in tor mode, it refuses .onion swap endpoints")
        return status

import os
import logging

import grpc

from satkas.core.p2p import api_pb2, api_pb2_grpc

logger = logging.getLogger('discovery_client')
logger.setLevel(logging.DEBUG if os.getenv('DEBUG') else logging.INFO)


def p2p_network():
    """P2P_NETWORK: 'satkas' (default, satkas P2P over Tor) or 'discovery'
    (a local p2p-market-discovery daemon)."""
    network = os.getenv('P2P_NETWORK', 'satkas').strip().lower()
    if network not in ('satkas', 'discovery'):
        logger.error(f"Unknown P2P_NETWORK {network!r}, using satkas")
        return 'satkas'
    return network


# satkas swap type <-> discovery SwapDirection, seen from the taker's side
# (from_asset -> to_asset). KAS->BTC means "a taker swaps KAS into BTC with this
# maker", i.e. the maker's satkas kas2btc. LN is the asset code for Lightning.
SWAP_TYPE_DIRECTION = {
    'kas2btc': ('KAS', 'BTC'),
    'btc2kas': ('BTC', 'KAS'),
    'kas2sat': ('KAS', 'LN'),
    'sat2kas': ('LN', 'KAS'),
}
DIRECTION_SWAP_TYPE = {v: k for k, v in SWAP_TYPE_DIRECTION.items()}


class DiscoveryClient:
    """gRPC client of the local p2p-market-discovery daemon.

    Unix socket <data_dir>/node.sock, service makers.api.v1.Node. Every call
    carries the cookie from <data_dir>/.cookie; the daemon writes a new one at
    each start, so it is read again for every call. The network carries only
    maker presence (MakerOnline / MakerOffline): no prices or amounts, which the
    taker fetches directly from each maker's swap endpoint.
    """

    def __init__(self, data_dir=None):
        self.data_dir = os.path.abspath(os.path.expanduser(
            data_dir or os.getenv('P2P_DISCOVERY_DATA_DIR', '~/.p2p-market-discovery')
        ))
        self.socket = os.getenv('P2P_DISCOVERY_SOCKET', os.path.join(self.data_dir, 'node.sock'))
        self._stub = None

    @property
    def stub(self):
        # Created on first use, inside the running event loop.
        if self._stub is None:
            channel = grpc.aio.insecure_channel(
                f"unix:{self.socket}",
                # Without it grpc-python sends the socket path as the HTTP/2
                # authority and every call fails with INTERNAL: Stream removed.
                options=[('grpc.default_authority', 'localhost')],
            )
            self._stub = api_pb2_grpc.NodeStub(channel)
        return self._stub

    def metadata(self):
        try:
            with open(os.path.join(self.data_dir, '.cookie')) as f:
                return [('authorization', f.read().strip())]
        except OSError:
            # Accepted by a daemon with [api] require_cookie = false.
            return []

    @staticmethod
    def _filter(from_asset=None, to_asset=None):
        # An empty field matches any asset.
        return api_pb2.DirectionFilter(from_asset=from_asset or '', to_asset=to_asset or '')

    async def publish_signed(self, envelope):
        await self.stub.PublishSigned(
            api_pb2.PublishSignedRequest(envelope=envelope), metadata=self.metadata(),
        )

    async def online_makers(self, from_asset=None, to_asset=None):
        response = await self.stub.OnlineMakers(
            api_pb2.OnlineMakersRequest(filter=self._filter(from_asset, to_asset)),
            metadata=self.metadata(),
        )
        return response.makers

    def events(self, from_asset=None, to_asset=None):
        return self.stub.Events(
            api_pb2.EventsRequest(filter=self._filter(from_asset, to_asset)),
            metadata=self.metadata(),
        )

    async def status(self):
        return await self.stub.Status(api_pb2.Empty(), metadata=self.metadata())

    async def log_status(self, prefix=''):
        try:
            status = await self.status()
        except grpc.aio.AioRpcError as e:
            logger.error(f"{prefix}p2p-market-discovery daemon at {self.socket} "
                         f"unreachable: {e.code().name}: {e.details()}")
            return None
        logger.info(
            f"{prefix}p2p-market-discovery daemon {status.peer_id[:12]}.. "
            f"({status.network_mode}), {status.connected_peers} peers, "
            f"makers mesh {status.mesh.mesh_peers}, {status.online_makers} online makers"
        )
        if status.network_mode != 'tor':
            logger.warning(f"{prefix}p2p-market-discovery daemon is not in tor mode, "
                           f"it refuses .onion swap endpoints")
        return status

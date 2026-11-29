import asyncio

from satkas.core.p2p.taker_p2p_node import TakerNode
from satkas.core.services import ServiceManager
from satkas.core.swapper.taker import Taker


class Runtime:
    """Core objects and their lifecycle, shared by the GUI and the headless server."""

    remote = False

    def __init__(self):
        self.service_manager = ServiceManager()
        self.taker = None
        self.taker_p2p = None

    async def start_services(self):
        sm = self.service_manager
        sm.initialize_services()
        await sm.detect_all_services()
        sm.enable_all_services()

    def start_taker(self):
        # Taker queues its resume task on creation; the quick swap screen
        # follows it by polling taker.resuming.
        self.taker = Taker(wallet_passwd='', service_manager=self.service_manager)
        self.taker_p2p = TakerNode(asyncio.get_running_loop(), self.taker)
        asyncio.create_task(self.taker_p2p.status_check(infinite_loop=True))

    def stop(self):
        self.service_manager.disable_all_services()

# TODO: remote daemon without the kaspawallet binary (mobile/docker):
# unary gRPC to kaspawalletd — not kaspad MessageStream, not klib/wallet.proto (PST).
# https://github.com/kaspanet/kaspad/blob/master/cmd/kaspawallet/daemon/pb/kaspawalletd.proto
# Vendor proto + stubs; map balance/new-address/pay → GetBalance/NewAddress/Send (sompi).
# start-daemon still needs a process if we spawn it locally.

import asyncio
import logging
import re
from contextlib import asynccontextmanager

import grpc

from satkas.core.klib import kaspawalletd_pb2
from satkas.core.klib import kaspawalletd_pb2_grpc
from satkas.core.services.base_service import BaseService
from satkas.core.db.models import Setting


logger = logging.getLogger('kaspawallet')
logging.getLogger('grpc').setLevel(logging.WARNING)


class KaspawalletService(BaseService):
    service_icon = "wallet"
    icon_style = "kaspa"
    default_path = 'kaspawallet'
    default_daemon_host = '127.0.0.1'
    default_daemon_port = 8082
    # kaspawalletd amounts are sompi. 1 KAS = 1e8 sompi.
    SOMPI_PER_KAS = 100_000_000
    # Banner text varies across versions; match txids by shape.
    TXID_RE = re.compile(r'\b[0-9a-f]{64}\b', re.IGNORECASE)

    def __init__(self, path=None):
        super().__init__()
        self.service_name = "Kaspawallet (Go)"
        self.service_status_string = ''
        self.is_enabled = False
        self.is_detected = False
        self.binary_path = path if path else self.default_path
        self.wallet_file_path = ''
        self.wallet_password = ''

        # Get kaspad connection details from kaspad service settings
        self.kaspad_host = Setting.get_value("service.kaspad.host", 'kaspad.satkas.com')
        self.kaspad_port = Setting.get_value("service.kaspad.port", 16110)

        self.daemon_host = Setting.get_value(
            "service.kaspawallet_go.daemon_host", self.default_daemon_host)
        self.daemon_port = Setting.get_value(
            "service.kaspawallet_go.daemon_port", self.default_daemon_port)
        self.internal_daemon = False
        self.internal_daemon_task = None
        self.internal_daemon_process = None
        self.update_status_task = None
        # Define configuration mapping - Format 3
        # Note: kaspad_host and kaspad_port are automatically set from kaspad service settings
        self.configs = {
            'binary_path': {
                'attr': 'binary_path',
                'default': self.default_path,
                'fallback': None,
                'type': str,
                'env': 'KASPAWALLET_BINARY'
            },
            'wallet_file_path': {
                'attr': 'wallet_file_path',
                'default': None,
                'fallback': None,
                'type': str,
                'env': 'KASPAWALLET_FILE'
            },
            'wallet_password': {
                'attr': 'wallet_password',
                'default': None,
                'fallback': None,
                'type': str,
                'env': 'KASPAWALLET_PASSWORD'
            },
            'daemon_host': {
                'attr': 'daemon_host',
                'default': self.default_daemon_host,
                'fallback': None,
                'type': str,
                'env': 'KASPAWALLET_DAEMON_HOST'
            },
            'daemon_port': {
                'attr': 'daemon_port',
                'default': self.default_daemon_port,
                'fallback': None,
                'type': int,
                'env': 'KASPAWALLET_DAEMON_PORT'
            },
            'internal_daemon': {
                'attr': 'internal_daemon',
                'default': None,
                'fallback': None,
                'type': bool,
                'env': 'KASPAWALLET_INTERNAL_DAEMON'
            }
        }
        self.load_config()
        self._notify_change(['service_name', 'service_status_string', 'is_enabled', 'is_detected'])

    def parse_config_string(self, text):
        self.binary_path = text

    @property
    def config_string(self):
        return f"{self.binary_path}"

    def reload_config(self):
        """
        Reload configuration and handle kaspad connection changes.
        If kaspad settings changed and daemon is running, restart it.
        """
        # Store old kaspad connection details
        old_kaspad_host = self.kaspad_host
        old_kaspad_port = self.kaspad_port

        # Reload configuration from configs
        super().reload_config()

        # Also reload kaspad connection details from settings (they're not in configs)
        new_kaspad_host = Setting.get_value("service.kaspad.host", 'kaspad.satkas.com')
        new_kaspad_port = Setting.get_value("service.kaspad.port", 16110)

        # Update attributes
        self.kaspad_host = new_kaspad_host
        self.kaspad_port = new_kaspad_port

        # Check if kaspad connection changed and daemon is running
        kaspad_changed = (self.kaspad_host != old_kaspad_host or
                         self.kaspad_port != old_kaspad_port)

        if kaspad_changed and self.internal_daemon and self.is_enabled:
            print(f"Kaspad connection changed from {old_kaspad_host}:{old_kaspad_port} "
                  f"to {self.kaspad_host}:{self.kaspad_port}, restarting daemon...")
            # Disable and re-enable to restart with new settings
            asyncio.create_task(self._restart_daemon_for_new_kaspad())

    async def _restart_daemon_for_new_kaspad(self):
        """Restart the daemon with new kaspad connection settings."""
        try:
            # Stop current daemon
            if self.internal_daemon_process:
                self.internal_daemon_process.terminate()
                try:
                    await asyncio.wait_for(self.internal_daemon_process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    self.internal_daemon_process.kill()
                self.internal_daemon_process = None

            # Cancel any existing daemon task
            if self.internal_daemon_task:
                self.internal_daemon_task.cancel()
                self.internal_daemon_task = None

            # Start daemon with new settings
            self.internal_daemon_task = asyncio.create_task(self.start_internal_daemon())

        except Exception as e:
            print(f"Error restarting daemon for new kaspad settings: {e}")
            self.is_enabled = False
            self._notify_change(['is_enabled'])

    @staticmethod
    async def run(*args):
        p = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await p.communicate()
        return out, err

    @asynccontextmanager
    async def _grpc_channel(self):
        channel = grpc.aio.insecure_channel(f'{self.daemon_host}:{self.daemon_port}')
        try:
            yield channel
        finally:
            await channel.close()

    def _optional_wallet_flags(self):
        """Omit -f/-p when empty so kaspawallet uses its default keys file."""
        args = []
        path = (self.wallet_file_path or '').strip()
        if path:
            args.extend(['-f', path])
        password = self.wallet_password or ''
        if password:
            args.extend(['-p', password])
        return args

    async def start_internal_daemon(self):
        self.internal_daemon_process = await asyncio.create_subprocess_exec(
            self.binary_path, 'start-daemon',
            *self._optional_wallet_flags(),
            '-s', f"{self.kaspad_host}:{self.kaspad_port}",
            '-l', f"{self.daemon_host}:{self.daemon_port}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        await self.internal_daemon_process.wait()
        # out, err = await self.internal_daemon_process.communicate()
        # print(self.internal_daemon_process.pid, out, err)
        # await asyncio.sleep(5)

    async def detect(self):
        if self.internal_daemon and self.internal_daemon_task is None:
            try:
                out, _err = await self.run(self.binary_path, 'version')
                detected = 'kaspawallet version' in out.decode()
            except OSError:
                detected = False
        else:
            detected = bool(await self.get_version())
        self.is_detected = detected
        self._notify_change(['is_detected'])
        return self.is_detected

    async def validate(self):
        # ToDo: manage validation rules for go kaspawallet
        return True

    def enable(self):
        if self.internal_daemon:
            self.internal_daemon_task = asyncio.create_task(self.start_internal_daemon())
        self.is_enabled = True
        self.update_status_task = asyncio.create_task(self.update_status(run_once=False))
        self._notify_change(['is_enabled'])

    def disable(self):
        if self.update_status_task:
            self.update_status_task.cancel()
            # asyncio.get_running_loop().run_until_complete(self.update_status_task)
            self.update_status_task = None
        if self.internal_daemon_process:
            self.internal_daemon_process.terminate()
            # print(self.internal_daemon_process)
            # print(self.internal_daemon_process.returncode)
            self.internal_daemon_process = None
        if self.internal_daemon_task:
            self.internal_daemon_task.cancel()
            self.internal_daemon_task = None
        self.is_enabled = False
        self._notify_change(['is_enabled'])

    async def update_status(self, run_once=True):
        while True:
            if self.is_detected:
                try:
                    balance = await self.get_balance()
                    status_string = f"Daemon: {self.daemon_host}:{self.daemon_port}\nBalance: {balance} KAS"
                except Exception as e:
                    status_string = 'Error getting balance'
                    self.is_detected = False
                    self._notify_change(['is_detected'])
                if status_string != self.service_status_string:
                    self.service_status_string = status_string
                    self._notify_change(['service_status_string'])
                await asyncio.sleep(10)
            else:
                await self.detect()
                await asyncio.sleep(1)
            if run_once:
                break

    async def binary_get_new_address(self):
        out, err = await self.run(
            self.binary_path, 'new-address',
            '-d', f"{self.daemon_host}:{self.daemon_port}",
        )
        try:
            out = out.decode().strip()
            address = out.split(':', maxsplit=1)[1].strip()
            logger.debug(f"New address: {address}")
            return address
        except Exception as e:
            logger.error(f"Error getting new address: {e}")
            return False

    async def get_version(self):
        try:
            async with self._grpc_channel() as channel:
                stub = kaspawalletd_pb2_grpc.kaspawalletdStub(channel)
                response = await stub.GetVersion(
                    kaspawalletd_pb2.GetVersionRequest(), timeout=2)
            return response.version
        except Exception as e:
            logger.debug(f"GetVersion failed: {e}")
            return False

    async def get_new_address(self):
        try:
            async with self._grpc_channel() as channel:
                stub = kaspawalletd_pb2_grpc.kaspawalletdStub(channel)
                response = await stub.NewAddress(kaspawalletd_pb2.NewAddressRequest())
            address = response.address
            logger.debug(f"New address: {address}")
            return address
        except Exception as e:
            logger.error(f"Error getting new address: {e}")
            return False

    async def binary_get_balance(self):
        out, err = await self.run(
            self.binary_path, 'balance',
            '-d', f"{self.daemon_host}:{self.daemon_port}",
        )
        out = out.decode().strip()
        try:
            balance = out.split()[-1]
            try:
                float(balance)
            except ValueError:
                balance = 0
            # if not balance.isdigit():
            #     balance = 0
        except:
            # print(err)
            if 'kaspawallet daemon is not running' in err.decode():
                self.is_enabled = False
                self._notify_change(['is_enabled'])
            balance = 0
        return balance

    async def get_balance(self):
        try:
            async with self._grpc_channel() as channel:
                stub = kaspawalletd_pb2_grpc.kaspawalletdStub(channel)
                response = await stub.GetBalance(kaspawalletd_pb2.GetBalanceRequest())
        except grpc.aio.AioRpcError as e:
            if e.code() == grpc.StatusCode.UNAVAILABLE:
                self.is_enabled = False
                self._notify_change(['is_enabled'])
            return 0
        except Exception:
            return 0
        if not response.available:
            return 0
        return f"{response.available / self.SOMPI_PER_KAS:.8f}"

    async def binary_pay(self, destination, amount, sm=None):
        """Send KAS. Returns the transaction id, or None if none could be parsed.

        None is not proof that nothing was sent — callers must treat a missing
        txid as a payment without a receipt.
        """
        out, err = await self.run(
            self.binary_path, 'send',
            '-d', f"{self.daemon_host}:{self.daemon_port}",
            '-t', destination,
            '-v', str(amount),
            *self._optional_wallet_flags(),
        )
        out = out.decode().strip()
        err = err.decode().strip()
        if 'Rejected transaction' in err and 'already spent by transaction' in err:
            logger.info('utxo spent: retrying in 3 seconds')
            await asyncio.sleep(3)
            return await self.binary_pay(destination, amount, sm=sm)
        if 'Insufficient funds for send' in err:
            logger.info('Not enough funds: retrying in 5 seconds')
            await asyncio.sleep(5)
            return await self.binary_pay(destination, amount, sm=sm)
        if err:
            logger.error(f"kaspawallet send: {err}")
        txids = self.TXID_RE.findall(out)
        if not txids:
            logger.error(f"kaspawallet send gave no transaction id: {out}")
            return None
        # Compound sends print one id per tx; the last pays the destination.
        logger.info(f"kaspawallet sent {amount} KAS to {destination}: {txids[-1]}")
        return txids[-1]

    async def pay(self, destination, amount, sm=None):
        """Send KAS. Returns the transaction id, or None if the daemon reported none.

        None is not proof that nothing was sent — callers must treat a missing
        txid as a payment without a receipt.
        """
        request = kaspawalletd_pb2.SendRequest(
            toAddress=destination,
            amount=int(round(float(amount) * self.SOMPI_PER_KAS)),
            password=self.wallet_password or '',
        )
        try:
            async with self._grpc_channel() as channel:
                stub = kaspawalletd_pb2_grpc.kaspawalletdStub(channel)
                response = await stub.Send(request, timeout=60)
        except grpc.aio.AioRpcError as e:
            detail = e.details() or ''
            if 'Rejected transaction' in detail and 'already spent by transaction' in detail:
                logger.info('utxo spent: retrying in 3 seconds')
                await asyncio.sleep(3)
                return await self.pay(destination, amount, sm=sm)
            if 'Insufficient funds for send' in detail:
                logger.info('Not enough funds: retrying in 5 seconds')
                await asyncio.sleep(5)
                return await self.pay(destination, amount, sm=sm)
            logger.error(f"kaspawallet send: {detail}")
            return None
        txids = list(response.txIDs)
        if not txids:
            logger.error('kaspawallet send gave no transaction id')
            return None
        logger.info(f"kaspawallet sent {amount} KAS to {destination}: {txids[-1]}")
        return txids[-1]

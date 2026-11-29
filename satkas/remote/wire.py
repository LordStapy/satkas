"""JSON framing shared by the remote server and its clients."""

import builtins
import dataclasses
import datetime
import json

from satkas.core.swapper import swap_errors


class RemoteError(Exception):
    """A daemon error whose type this side does not know."""

    def __init__(self, type_name, message):
        super().__init__(f'{type_name}: {message}')
        self.type_name = type_name


def _default(value):
    # str(datetime) matches peewee's storage format.
    if isinstance(value, (datetime.datetime, datetime.date)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if callable(getattr(value, 'as_dict', None)):
        return value.as_dict()
    raise TypeError(f'{type(value).__name__} is not JSON encodable')


def encode(frame):
    return json.dumps(frame, default=_default)


def error_frame(exc):
    return {'type': type(exc).__name__, 'message': str(exc)}


def error_from(frame):
    """Rebuild a daemon error: swap errors, ExternalWalletRequired, builtins."""
    name, message = frame.get('type') or '', frame.get('message', '')
    if name == 'ExternalWalletRequired':
        # Importing satkas.core.services loads every service, so only on demand.
        from satkas.core.services.base_service import ExternalWalletRequired
        return ExternalWalletRequired(message)
    cls = getattr(swap_errors, name, None) or getattr(builtins, name, None)
    if isinstance(cls, type) and issubclass(cls, Exception):
        return cls(message)
    return RemoteError(name, message)

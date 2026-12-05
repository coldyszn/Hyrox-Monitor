"""Atomic private state writes and a process-lifetime lock."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import tempfile

from .errors import MonitorError


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(value, handle, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (ValueError, OSError):
        raise MonitorError('Cannot read saved data; refusing to discard history') from None


def initial_state():
    return {'version': 2, 'statuses': {}, 'pending': [], 'api_failures': 0,
            'api_next': 0, 'last_success': None}


def read_state(path):
    if not Path(path).exists():
        return initial_state()
    state = read_json(path)
    def nonnegative(value):
        return type(value) in (float, int) and math.isfinite(value) and value >= 0

    try:
        if (not isinstance(state, dict) or state.get('version') != 2
                or not isinstance(state['statuses'], dict)
                or not all(type(value) is bool for value in state['statuses'].values())
                or not isinstance(state['pending'], list)
                or type(state['api_failures']) is not int or state['api_failures'] < 0):
            raise ValueError()
        for field in ('api_next', 'discord_next', 'reservation_block_until'):
            if not nonnegative(state.get(field, 0)):
                raise ValueError()
        for item in state['pending']:
            if (not isinstance(item, dict) or not isinstance(item['label'], str)
                    or not nonnegative(item['next']) or type(item['failures']) is not int
                    or item['failures'] < 0):
                raise ValueError()
            if item.get('kind') == 'health':
                if not isinstance(item['message'], str):
                    raise ValueError()
            elif (not isinstance(item['ticket'], str) or item['unit'] not in ('team', 'ticket')
                  or not nonnegative(item['available'])
                  or type(item.get('reservation_attempted', False)) is not bool):
                raise ValueError()
            if 'reservation' in item:
                hold = item['reservation']
                if not isinstance(hold['link'], str) or not nonnegative(hold['expires']):
                    raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise MonitorError('State format is invalid or obsolete; refusing to reset history') from None
    return state


@contextmanager
def process_lock(path):
    """OS locks are released on exit/crash; the empty lock file may remain."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, 'a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                if not handle.read(1):
                    handle.write(b'0')
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise MonitorError('Another monitor is already using this data directory') from None
        try:
            yield
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)

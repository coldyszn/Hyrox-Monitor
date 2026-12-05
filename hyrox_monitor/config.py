"""Private environment settings and portable, non-secret saved selections."""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from .errors import MonitorError


@dataclass(frozen=True)
class Settings:
    booking_url: str
    event_id: str
    ticket_ids: tuple
    quantity: int
    interval: int

    @property
    def state_key(self):
        # Quantity and order affect reservation semantics; interval does not.
        data = [self.event_id, self.ticket_ids, self.quantity]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()[:24]

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        try:
            result = cls(data['booking_url'], data['event_id'], tuple(data['ticket_ids']),
                         data['quantity'], data['interval'])
            validate_event_url(result.booking_url)
            if not re.fullmatch(r'[a-f0-9]{24}', result.event_id):
                raise ValueError()
            if not result.ticket_ids or len(set(result.ticket_ids)) != len(result.ticket_ids):
                raise ValueError()
            if not all(isinstance(t, str) and re.fullmatch(r'[a-f0-9]{24}', t) for t in result.ticket_ids):
                raise ValueError()
            if type(result.quantity) is not int or result.quantity < 1:
                raise ValueError()
            if type(result.interval) is not int or result.interval < 10:
                raise ValueError()
            return result
        except (KeyError, TypeError, ValueError):
            raise MonitorError('Saved setup is invalid; run with --setup to replace it') from None


def validate_event_url(value):
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        trusted = any(host == root or host.endswith('.' + root)
                      for root in ('hyrox.com', 'vivenu.com'))
        if (parsed.scheme != 'https' or not trusted or parsed.username or parsed.password
                or parsed.port not in (None, 443)):
            raise ValueError()
        return parsed
    except ValueError:
        raise MonitorError('Use an HTTPS HYROX or Vivenu ticketing link') from None


def load_env(path):
    """Read literal KEY=VALUE pairs; process environment takes precedence."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, separator, value = line.partition('=')
        if not separator or not re.fullmatch(r'[A-Z][A-Z0-9_]*', key.strip()):
            raise MonitorError('Invalid .env entry; use KEY=VALUE')
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def discord_settings():
    value = os.environ.get('DISCORD_WEBHOOK_URL', '')
    if not re.fullmatch(r'https://discord\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+', value):
        raise MonitorError('Set DISCORD_WEBHOOK_URL in .env to a valid Discord webhook URL')
    mention = os.environ.get('DISCORD_USER_ID', '')
    if mention and not re.fullmatch(r'[0-9]{1,20}', mention):
        raise MonitorError('DISCORD_USER_ID must be numeric or empty')
    return value + '?wait=true', mention

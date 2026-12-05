"""Bounded HTTP requests with sanitized errors and server backoff."""
import json
import math
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime

from .errors import MonitorError

CHECKOUT_API = 'https://vivenu.com/api/checkout'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def finite_delay(value):
    delay = float(value)
    return max(0, delay) if math.isfinite(delay) else 0


def retry_seconds(headers, body=None):
    value = headers.get('Retry-After')
    try:
        return finite_delay(value)
    except (TypeError, ValueError):
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, AttributeError, OverflowError):
            pass
    try:
        return finite_delay((body or {}).get('retry_after', 0))
    except (TypeError, ValueError, AttributeError):
        return 0


class HttpClient:
    def request(self, url, payload=None, *, origin=None, referer=None, text=False):
        headers = {'Accept': 'text/html' if text else 'application/json',
                   'User-Agent': 'HyroxAvailabilityMonitor/2.0'}
        data = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(payload).encode()
        if origin:
            headers.update(Origin=origin, Referer=referer, **{'Accept-Language': 'en'})
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
                raw = response.read(4_000_001)
                if len(raw) > 4_000_000:
                    raise MonitorError('Response exceeds size limit')
                if response.status not in (200, 201, 204):
                    raise MonitorError('Unexpected HTTP status')
                if response.status == 204:
                    return None
                if text:
                    return raw.decode('utf-8')
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read(8192))
            except (ValueError, UnicodeError):
                body = None
            delay = retry_seconds(exc.headers, body)
            if exc.code in (401, 403):
                delay = max(delay, 900)
            raise MonitorError(f'HTTP {exc.code}', delay) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise MonitorError('Network request failed') from None
        except (ValueError, UnicodeError):
            raise MonitorError('Response could not be decoded') from None

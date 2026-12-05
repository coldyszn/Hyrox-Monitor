"""Build explicit carts and accept only exact, live reservation responses."""
from collections import Counter
from datetime import datetime
import time
from urllib.parse import urlencode, urlsplit
import uuid

from .errors import MonitorError
from .inventory import number
from .transport import CHECKOUT_API


def payload_for(catalog, option, quantity):
    items = []
    for ticket_id in option.members:
        ticket = catalog.tickets[ticket_id]
        try:
            item = {key: ticket[key] for key in ('name', 'price', 'categoryRef', 'taxRate')}
            if number(item['price']) < 0 or number(item['taxRate']) < 0:
                raise MonitorError('Invalid ticket price or tax')
        except KeyError:
            raise MonitorError('Missing checkout ticket data') from None
        item.update(_id=str(uuid.uuid4()), ticketTypeId=ticket_id, amount=quantity, type='ticket')
        if items:
            item['triggeredBy'] = items[0]['_id']
        items.append(item)
    payload = {'type': 'transaction', 'eventId': catalog.event['_id'], 'items': items,
               'preferredLanguage': 'en', 'salesChannelId': 'sch-web'}
    for source, target in (('underShopId', 'shopId'), ('channelId', 'channelId')):
        if catalog.event.get(source):
            payload[target] = catalog.event[source]
    return payload


def validate_reservation(data, settings, option, now):
    try:
        expires = datetime.fromisoformat(data['expiresAt'].replace('Z', '+00:00')).timestamp()
        checkout_id, secret = data['_id'], data['secret']
        groups = data['items']
        if (data['status'] != 'NEW' or data['type'] != 'transaction'
                or expires <= now + 30 or expires > now + 3600
                or not isinstance(checkout_id, str) or len(checkout_id) != 24
                or any(c not in '0123456789abcdef' for c in checkout_id)
                or not isinstance(secret, str) or not secret or len(secret) > 200
                or len(groups) != 1 or groups[0]['eventId'] != settings.event_id):
            raise ValueError()
        group = groups[0]
        counts = Counter()
        for ticket in group['tickets']:
            if type(ticket['amount']) is not int or ticket['amount'] < 1:
                raise ValueError()
            counts[ticket['ticketTypeId']] += ticket['amount']
        if (counts != Counter(dict.fromkeys(option.members, settings.quantity))
                or group.get('products') or group.get('additionalItems')):
            raise ValueError()
        return {'link': settings.booking_url + '?' + urlencode(
            {'checkoutId': checkout_id, 'secret': secret, 'step': 2}), 'expires': expires}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise MonitorError('Checkout response did not confirm the exact requested reservation') from None


def reserve(client, catalog, settings, option, payload):
    parsed = urlsplit(settings.booking_url)
    data = client.request(CHECKOUT_API, payload,
                          origin=f'{parsed.scheme}://{parsed.netloc}', referer=settings.booking_url)
    return validate_reservation(data, settings, option, time.time())

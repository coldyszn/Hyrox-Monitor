"""Persistent restock episodes, conservative reservation attempts and delivery."""
import logging
import time

from .errors import MonitorError
from .inventory import Catalog, api_url
from .notifications import alert_payload
from .reservations import payload_for, reserve
from .storage import save_json

LOG = logging.getLogger(__name__)


class Monitor:
    def __init__(self, settings, options, state, path, client, webhook, mention=''):
        self.settings = settings
        self.options = {option.ticket_id: option for option in options}
        self.state, self.path = state, path
        self.client, self.webhook, self.mention = client, webhook, mention
        signatures = {key: option.signature() for key, option in self.options.items()}
        if state.get('selection', signatures) != signatures:
            raise MonitorError('Saved ticket structure changed; review the event before continuing')
        if any(p.get('kind') != 'health' and p.get('ticket') not in self.options
               for p in state['pending']):
            raise MonitorError('State contains an unrelated selection; refusing to continue')
        state['selection'] = signatures

    def save(self):
        save_json(self.path, self.state)

    def health(self, label, message, now, **extra):
        self.state['pending'].append({'kind': 'health', 'label': label, 'message': message,
                                      'next': now, 'failures': 0, **extra})

    def observe(self, stocks, now):
        state = self.state
        for key, option in self.options.items():
            stock = stocks[key]
            available = stock > 0
            if available and state['statuses'].get(key) is not True:
                state['pending'].append({'ticket': key, 'label': option.label, 'unit': option.unit,
                                         'available': stock, 'next': now, 'failures': 0})
                LOG.info('Availability detected for selected option')
            for pending in state['pending']:
                if pending.get('ticket') == key:
                    pending['available'] = stock
            if not available:
                state['pending'] = [p for p in state['pending']
                                    if p.get('ticket') != key or p.get('reservation')]
            state['statuses'][key] = available
        state['last_success'] = now

    def reserve_one(self, catalog, now):
        state = self.state
        if now < state.get('reservation_block_until', 0):
            return
        for item in state['pending'][:]:
            if item.get('kind') == 'health' or item.get('reservation_attempted'):
                continue
            option = self.options[item['ticket']]
            if not catalog.stock(option, self.settings.quantity):
                continue
            payload = payload_for(catalog, option, self.settings.quantity)
            item['reservation_attempted'] = True
            state['reservation_block_until'] = now + 900
            self.save()  # Durable marker BEFORE POST; no retry on ambiguous outcomes.
            try:
                item['reservation'] = reserve(self.client, catalog, self.settings, option, payload)
                state.pop('reservation_block_until', None)
                LOG.info('Requested ticket quantity reserved; unpaid checkout queued')
            except MonitorError as exc:
                state['reservation_block_until'] = max(now + 900, now + exc.retry_after)
                self.health('automatic reservation failed',
                            f'{exc}. A manual link follows if stock remains available. '
                            'This attempt will not be retried; a timed-out request may have created a hold.', now)
                LOG.warning('Reservation failed: %s', exc)
            self.save()
            return

    def poll(self, now):
        state = self.state
        try:
            catalog = Catalog(self.client.request(api_url(self.settings.event_id)), self.settings.event_id)
            stocks = {key: catalog.stock(option, self.settings.quantity)
                      for key, option in self.options.items()}
            self.observe(stocks, time.time())
            incident = state.pop('backend_incident', None)
            if incident:
                state['pending'] = [p for p in state['pending'] if not p.get('backend_health')]
                self.health('inventory checks recovered', 'Valid inventory responses have resumed.', now)
            state['api_failures'] = 0
            state['api_next'] = now + self.settings.interval
            self.reserve_one(catalog, time.time())
            LOG.info('Inventory checked: %d of %d selected options meet requested quantity',
                     sum(value > 0 for value in stocks.values()), len(stocks))
        except MonitorError as exc:
            state['api_failures'] += 1
            delay = max(exc.retry_after, min(900, self.settings.interval * 2 ** min(state['api_failures'], 5)))
            state['api_next'] = time.time() + delay
            if not state.get('backend_incident') and (state['api_failures'] >= 3 or str(exc) in ('HTTP 401', 'HTTP 403', 'HTTP 429')):
                state['backend_incident'] = True
                self.health('inventory checks failing',
                            f'{exc}. Availability is unknown; checks will back off.', now, backend_health=True)
            LOG.warning('Inventory unknown: %s; retry in %.0fs', exc, delay)
        self.save()

    def deliver_one(self, now):
        state = self.state
        state['pending'] = [p for p in state['pending']
                            if not p.get('reservation') or p['reservation']['expires'] > now + 10]
        if now < state.get('discord_next', 0):
            return
        item = next((p for p in state['pending'] if p['next'] <= now and (
            p.get('kind') == 'health' or p.get('reservation') or
            (state.get('api_failures', 0) == 0 and p.get('available', 0) > 0 and p.get('reservation_attempted')))), None)
        if item is None:
            return
        try:
            self.client.request(self.webhook, alert_payload(item, self.settings, self.mention))
        except MonitorError as exc:
            item['failures'] += 1
            delay = max(exc.retry_after, min(900, 5 * 2 ** min(item['failures'] - 1, 8)))
            state['discord_next'] = now + delay
            LOG.warning('Discord delivery failed: %s; retry in %.0fs', exc, delay)
        else:
            state['pending'].remove(item)
            state['discord_next'] = now + 2
            LOG.info('Discord notification delivered')
        self.save()

    def run(self, stop):
        LOG.info('Monitoring every %ds; no startup test reservations or messages', self.settings.interval)
        self.save()
        while not stop.is_set():
            now = time.time()
            if now >= self.state.get('api_next', 0):
                self.poll(now)
            self.deliver_one(time.time())
            stop.wait(1)
        LOG.info('Monitor stopped')

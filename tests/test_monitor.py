"""Synthetic events only. All external requests are mocked."""
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from hyrox_monitor import cli
from hyrox_monitor.config import Settings, discord_settings, load_env, validate_event_url
from hyrox_monitor.engine import Monitor
from hyrox_monitor.errors import MonitorError
from hyrox_monitor.inventory import Catalog, api_url, resolve_event
from hyrox_monitor.notifications import alert_payload
from hyrox_monitor.reservations import payload_for, validate_reservation
from hyrox_monitor.storage import initial_state, process_lock, read_state, save_json
from hyrox_monitor.transport import CHECKOUT_API, HttpClient, retry_seconds

EVENT = 'a' * 24
FIRST = 'b' * 24
SECOND = 'c' * 24
SINGLE = 'd' * 24
BOOKING = f'https://vivenu.com/checkout/{EVENT}'


def fixture():
    event = {'_id': EVENT, 'name': 'Example race', 'saleStatus': 'onSale', 'seating': False,
             'useTimeSlots': False, 'v': 100, 'max': 12, 'min': 1,
             'tickets': [], 'categories': [{'ref': 'race', 'v': 20}],
             'groups': [], 'cartAutomationRules': []}
    for ticket_id, key, label in ((FIRST, 'DOUBLES_OPEN_X', 'Mixed doubles | Day one'),
                                   (SECOND, 'DOUBLES_OPEN_X', 'Companion'),
                                   (SINGLE, 'SINGLE_PRO_W', 'Singles pro | Day one')):
        event['tickets'].append({'id': ticket_id, 'name': label, 'v': 8, 'active': True,
            'categoryRef': 'race', 'price': 100, 'taxRate': 0.1, 'ignoreForMaxAmounts': False,
            'meta': {'competition_class_matching_key': key}})
        event['groups'].append({'_id': ticket_id, 'tickets': [ticket_id]})
    event['tickets'][1]['styleOptions'] = {'hiddenInSelectionArea': True}
    event['tickets'][1].update(conditionalAvailability=True, conditionalAvailabilityMode='blockCheckout',
        rules=[{'concatenation': 'OR', 'ticketGroup': FIRST, 'min': 1, 'max': 6,
                'minAmountPerOrder': 1, 'maxAmountPerOrder': 6}])
    event['cartAutomationRules'].append({'triggerType': 'hasBeenAdded', 'triggerTargetGroup': FIRST,
        'thenType': 'autoAdd', 'thenTargets': [{'thenTargetType': 'ticketGroup',
        'thenTargetGroup': SECOND, 'thenTargetMin': 1}]})
    return event


def settings(ids=(FIRST,), quantity=1):
    return Settings(BOOKING, EVENT, ids, quantity, 10)


def response(option, quantity=1, now=100):
    return {'_id': 'e' * 24, 'secret': 'synthetic-checkout-token', 'status': 'NEW', 'type': 'transaction',
        'expiresAt': datetime.fromtimestamp(now + 900, timezone.utc).isoformat(),
        'items': [{'eventId': EVENT, 'tickets': [{'ticketTypeId': t, 'amount': quantity}
                                                for t in option.members]}]}


class InventoryTests(unittest.TestCase):
    def test_discovers_sold_out_singles_and_pairs_without_companion(self):
        event = fixture()
        for ticket in event['tickets']:
            ticket['v'] = 0
        options, unsupported = Catalog(event, EVENT).discover()
        self.assertEqual([o.ticket_id for o in options], [FIRST, SINGLE])
        self.assertFalse(unsupported)
        self.assertEqual(options[0].members, (FIRST, SECOND))

    def test_quantities_and_shared_capacity(self):
        event = fixture()
        catalog = Catalog(event, EVENT)
        pair = catalog.option(FIRST)
        self.assertEqual(catalog.stock(pair, 2), 8)
        event['categories'][0]['v'] = 3
        self.assertEqual(catalog.stock(pair, 2), 0)
        self.assertEqual(catalog.stock(pair, 1), 1)
        event['categories'][0]['v'] = 20
        event['v'] = 3
        self.assertEqual(catalog.stock(pair, 2), 0)
        event['v'] = 100
        event['tickets'][1]['v'] = 1
        self.assertEqual(catalog.stock(pair, 2), 0)

    def test_single_quantity(self):
        catalog = Catalog(fixture(), EVENT)
        self.assertEqual(catalog.stock(catalog.option(SINGLE), 3), 8)
        self.assertEqual(catalog.stock(catalog.option(SINGLE), 9), 0)

    def test_order_limits_and_conditional_rules(self):
        for location in ('event', 'category', 'ticket', 'rule'):
            event = fixture()
            if location == 'event': event['max'] = 3
            if location == 'category': event['categories'][0]['maxAmountPerOrder'] = 3
            if location == 'ticket': event['tickets'][0]['maxAmountPerOrder'] = 1
            if location == 'rule': event['tickets'][1]['rules'][0]['max'] = 1
            catalog = Catalog(event, EVENT)
            with self.subTest(location=location):
                self.assertEqual(catalog.stock(catalog.option(FIRST), 2), 0)

    def test_optional_addons_ignored_required_addons_rejected(self):
        event = fixture()
        event['cartAutomationRules'].append({'triggerType': 'hasBeenAdded', 'triggerTargetGroup': FIRST,
            'thenType': 'chooseFrom', 'thenTargets': [{'thenTargetMin': 0}]})
        self.assertEqual(Catalog(event, EVENT).option(FIRST).members, (FIRST, SECOND))
        event['cartAutomationRules'][-1]['thenTargets'][0]['thenTargetMin'] = 1
        with self.assertRaises(MonitorError): Catalog(event, EVENT).option(FIRST)

    def test_unsupported_events_and_changed_pair_fail_closed(self):
        for field in ('seating', 'useTimeSlots'):
            event = fixture()
            event[field] = True
            with self.assertRaises(MonitorError): Catalog(event, EVENT)
        event = fixture()
        option = Catalog(event, EVENT).option(FIRST)
        event['tickets'][1]['meta']['competition_class_matching_key'] = 'DOUBLES_PRO_X'
        with self.assertRaises(MonitorError): Catalog(event, EVENT).stock(option, 1)

    def test_missing_or_invalid_capacity_is_not_sold_out(self):
        for value in (None, True, float('nan'), '8'):
            event = fixture()
            event['tickets'][0]['v'] = value
            catalog = Catalog(event, EVENT)
            with self.assertRaises(MonitorError): catalog.stock(catalog.option(FIRST), 1)

    def test_url_resolution_and_rejection(self):
        client = Mock()
        client.request.return_value = fixture()
        event_id, booking, _ = resolve_event(BOOKING + '?tracking=ignored', client)
        self.assertEqual((event_id, booking), (EVENT, BOOKING))
        client.request.assert_called_once_with(api_url(EVENT))
        for value in ('http://vivenu.com/test', 'https://vivenu.com.evil.test/',
                      'https://user:password@vivenu.com/', 'https://localhost/', 'https://vivenu.com:444/'):
            with self.assertRaises(MonitorError): validate_event_url(value)
        client.request.side_effect = [f'<a href="{BOOKING}">Book</a>', fixture()]
        self.assertEqual(resolve_event('https://vivenu.com/event/example', client)[0], EVENT)

    def test_ambiguous_event_page_never_selects_arbitrarily(self):
        client = Mock()
        client.request.return_value = f'/checkout/{EVENT} /checkout/{FIRST}'
        with self.assertRaises(MonitorError): resolve_event('https://vivenu.com/event/example', client)


class ReservationTests(unittest.TestCase):
    def test_payload_quantity_and_companion(self):
        catalog = Catalog(fixture(), EVENT)
        payload = payload_for(catalog, catalog.option(FIRST), 2)
        a, b = payload['items']
        self.assertEqual([a['amount'], b['amount']], [2, 2])
        self.assertEqual(b['triggeredBy'], a['_id'])
        self.assertEqual(payload['eventId'], EVENT)

    def test_validate_exact_quantity_and_no_addons(self):
        option = Catalog(fixture(), EVENT).option(FIRST)
        good = response(option, 2)
        self.assertIn('checkoutId=', validate_reservation(good, settings(quantity=2), option, 100)['link'])
        for change in ('quantity', 'extra', 'expired', 'event', 'missing', 'bool'):
            data = copy.deepcopy(good)
            if change == 'quantity': data['items'][0]['tickets'][0]['amount'] = 1
            if change == 'extra': data['items'][0]['products'] = [{'name': 'Photo'}]
            if change == 'expired': data['expiresAt'] = '1970-01-01T00:00:00Z'
            if change == 'event': data['items'][0]['eventId'] = FIRST
            if change == 'missing': data['items'][0]['tickets'].pop()
            if change == 'bool': data['items'][0]['tickets'][0]['amount'] = True
            with self.subTest(change=change), self.assertRaises(MonitorError):
                validate_reservation(data, settings(quantity=2), option, 100)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'state.json'
        self.event = fixture()
        self.catalog = Catalog(self.event, EVENT)
        self.option = self.catalog.option(FIRST)
        self.client = Mock()
        self.monitor = Monitor(settings(), [self.option], initial_state(), self.path, self.client, 'mock-webhook')
        self.state = self.monitor.state

    def test_stop_before_loop_has_no_startup_network_actions(self):
        stop = threading.Event()
        stop.set()
        self.monitor.run(stop)
        self.client.request.assert_not_called()
        self.assertEqual(self.state['pending'], [])

    def test_persist_before_post_and_never_repeat_continuous_stock(self):
        self.monitor.observe({FIRST: 8}, 100)
        def post(url, payload, **kwargs):
            saved = read_state(self.path)
            self.assertTrue(saved['pending'][0]['reservation_attempted'])
            self.assertEqual(saved['reservation_block_until'], 1000)
            self.assertEqual(url, CHECKOUT_API)
            return response(self.option)
        self.client.request.side_effect = post
        with patch('hyrox_monitor.reservations.time.time', return_value=100):
            self.monitor.reserve_one(self.catalog, 100)
            self.monitor.observe({FIRST: 8}, 110)
            self.monitor.reserve_one(self.catalog, 110)
        self.assertEqual(self.client.request.call_count, 1)
        self.assertNotIn('reservation_block_until', self.state)

    def test_timeout_survives_restart_no_retry_even_after_cooldown(self):
        self.monitor.observe({FIRST: 8}, 100)
        self.client.request.side_effect = MonitorError('Network request failed')
        self.monitor.reserve_one(self.catalog, 100)
        restored = Monitor(settings(), [self.option], read_state(self.path), self.path, self.client, 'mock-webhook')
        restored.reserve_one(self.catalog, 1100)
        self.assertEqual(self.client.request.call_count, 1)
        self.assertTrue(any(p.get('kind') == 'health' for p in restored.state['pending']))

    def test_new_restock_creates_hold_while_previous_is_live(self):
        self.client.request.return_value = response(self.option)
        with patch('hyrox_monitor.reservations.time.time', return_value=100):
            self.monitor.observe({FIRST: 8}, 100)
            self.monitor.reserve_one(self.catalog, 100)
            self.monitor.observe({FIRST: 0}, 101)
            self.monitor.observe({FIRST: 8}, 102)
            self.monitor.reserve_one(self.catalog, 102)
        self.assertEqual(self.client.request.call_count, 2)

    def test_second_selection_can_reserve_while_first_is_live(self):
        # A second singles option exercises independent selection state; UI keeps units consistent.
        single = self.catalog.option(SINGLE)
        monitor = Monitor(settings((FIRST, SINGLE)), [self.option, single], initial_state(), self.path,
                          self.client, 'mock-webhook')
        monitor.observe({FIRST: 8, SINGLE: 8}, 100)
        self.client.request.side_effect = [response(self.option), response(single)]
        with patch('hyrox_monitor.reservations.time.time', return_value=100):
            monitor.reserve_one(self.catalog, 100)
            monitor.reserve_one(self.catalog, 110)
        self.assertEqual(self.client.request.call_count, 2)

    def test_live_hold_delivered_during_stock_outage(self):
        self.monitor.observe({FIRST: 8}, 100)
        self.state['pending'][0]['reservation'] = validate_reservation(response(self.option), settings(), self.option, 100)
        self.state['api_failures'] = 3
        self.monitor.observe({FIRST: 0}, 101)
        self.monitor.deliver_one(102)
        payload = self.client.request.call_args.args[1]
        self.assertIn('Reserved: 1 team (2 athlete tickets)', payload['content'])
        self.assertEqual(payload['allowed_mentions']['users'], [])
        self.assertEqual(self.state['pending'], [])

    def test_expired_hold_removed_without_send(self):
        self.monitor.observe({FIRST: 8}, 100)
        self.state['pending'][0]['reservation'] = {'link': 'private', 'expires': 110}
        self.monitor.deliver_one(110)
        self.client.request.assert_not_called()
        self.assertEqual(self.state['pending'], [])

    def test_failed_poll_does_not_rearm_and_honors_backoff(self):
        self.state['statuses'][FIRST] = True
        self.client.request.side_effect = MonitorError('HTTP 429', 1200)
        with patch('hyrox_monitor.engine.time.time', return_value=100):
            self.monitor.poll(100)
        self.assertTrue(self.state['statuses'][FIRST])
        self.assertEqual(self.state['api_next'], 1300)
        self.assertEqual(len(self.state['pending']), 1)

    def test_discord_rate_limit_is_global(self):
        self.monitor.health('test', 'synthetic', 100)
        self.client.request.side_effect = MonitorError('HTTP 429', 100)
        self.monitor.deliver_one(100)
        self.monitor.deliver_one(101)
        self.assertEqual(self.client.request.call_count, 1)
        self.assertEqual(self.state['discord_next'], 200)

    def test_changed_selection_signature_refused(self):
        self.state['selection'][FIRST] = ['different', [FIRST]]
        with self.assertRaises(MonitorError):
            Monitor(settings(), [self.option], self.state, self.path, self.client, 'mock-webhook')


class ConfigurationTests(unittest.TestCase):
    def test_env_literal_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'DISCORD_USER_ID': '123'}, clear=True):
            path = Path(folder) / '.env'
            path.write_text('DISCORD_USER_ID=456\nEXAMPLE="$(literal)"\n')
            load_env(path)
            self.assertEqual(os.environ['DISCORD_USER_ID'], '123')
            self.assertEqual(os.environ['EXAMPLE'], '$(literal)')

    def test_config_round_trip_and_identity(self):
        original = settings(quantity=2)
        self.assertEqual(Settings.from_dict(json.loads(json.dumps(original.to_dict()))), original)
        self.assertNotEqual(original.state_key, settings(quantity=1).state_key)
        data = original.to_dict()
        data['interval'] = 1
        with self.assertRaises(MonitorError): Settings.from_dict(data)

    def test_invalid_webhook_is_not_exposed(self):
        with patch.dict(os.environ, {'DISCORD_WEBHOOK_URL': 'private-value'}, clear=True):
            with self.assertRaises(MonitorError) as error: discord_settings()
            self.assertNotIn('private-value', str(error.exception))

    def test_state_roundtrip_and_corrupt_state_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            save_json(path, initial_state())
            self.assertEqual(read_state(path), initial_state())
            if os.name != 'nt': self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text('invalid')
            with self.assertRaises(MonitorError): read_state(path)

    @unittest.skipIf(os.name == 'nt', 'Windows lock requires platform validation')
    def test_second_process_lock_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'monitor.lock'
            with process_lock(path):
                with self.assertRaises(MonitorError):
                    with process_lock(path): pass
            with process_lock(path): pass

    def test_interactive_doubles_quantity_and_polling(self):
        client = Mock()
        client.request.return_value = fixture()
        with patch('builtins.input', side_effect=[BOOKING, '1', '2', '5', '20']), patch('builtins.print') as output:
            config, options = cli.setup(client)
        self.assertEqual(config.quantity, 2)
        self.assertEqual(config.interval, 20)
        self.assertEqual(config.ticket_ids, (FIRST,))
        self.assertTrue(any('4 athlete tickets' in str(call) for call in output.call_args_list))
        self.assertEqual(client.request.call_count, 1)

    def test_check_does_not_write_notify_or_reserve(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            save_json(path, settings().to_dict())
            with patch.object(HttpClient, 'request', return_value=fixture()) as request, patch('builtins.print'):
                self.assertEqual(cli.main(['--check', '--data-dir', folder]), 0)
            request.assert_called_once_with(api_url(EVENT))
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_unattended_restart_does_not_require_startup_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            option = Catalog(fixture(), EVENT).option(FIRST)
            save_json(Path(folder) / 'config.json', {**settings().to_dict(), 'options': [option.to_dict()]})
            with patch.object(cli, 'discord_settings', return_value=('mock-webhook', '')), \
                 patch.object(HttpClient, 'request') as request, patch.object(Monitor, 'run') as run:
                self.assertEqual(cli.main(['--non-interactive', '--data-dir', folder,
                                          '--env-file', str(Path(folder) / 'missing.env')]), 0)
            request.assert_not_called()
            run.assert_called_once()

    def test_malformed_state_fields_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.json'
            for field, value in [('pending', [{}]), ('api_failures', 'wrong'), ('statuses', {'ticket': 1})]:
                state = initial_state()
                state[field] = value
                save_json(path, state)
                with self.subTest(field=field), self.assertRaises(MonitorError): read_state(path)

    def test_retry_after_parsing(self):
        self.assertEqual(retry_seconds({'Retry-After': '120'}), 120)
        self.assertEqual(retry_seconds({}, {'retry_after': 3}), 3)
        self.assertEqual(retry_seconds({'Retry-After': 'inf'}), 0)


if __name__ == '__main__':
    unittest.main()

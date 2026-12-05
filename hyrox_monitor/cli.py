"""Interactive setup and unattended startup using a saved configuration."""
import argparse
import logging
from pathlib import Path
import signal
import sys
import threading

from .config import Settings, discord_settings, load_env
from .engine import Monitor
from .errors import MonitorError
from .inventory import Catalog, Option, api_url, resolve_event
from .storage import process_lock, read_json, read_state, save_json
from .transport import HttpClient


def positive_integer(prompt, *, minimum=1, default=None):
    while True:
        value = input(prompt).strip()
        if not value and default is not None:
            return default
        if value.isascii() and value.isdigit() and int(value) >= minimum:
            return int(value)
        print(f'Enter a whole number of at least {minimum}.')


def setup(client):
    while True:
        try:
            event_id, booking, event = resolve_event(input('HYROX / Vivenu event ticketing link: ').strip(), client)
            catalog = Catalog(event, event_id)
            options, unsupported = catalog.discover()
            if not options:
                raise MonitorError('No supported singles or doubles entries found for this event')
            break
        except MonitorError as exc:
            print(str(exc))
    print(f'\nEvent: {event.get("name", "HYROX event")}')
    for index, option in enumerate(options, 1):
        stock = catalog.stock(option, 1)
        status = 'available' if stock else 'unavailable for one complete entry'
        unit = '1 team = 2 athlete tickets' if option.doubles else '1 athlete ticket'
        print(f'  {index}. {option.label} — {unit} — {status}')
    if unsupported:
        print('\nUnsupported options (not selectable):')
        for label, reason in unsupported:
            print(f'  {label}: {reason}')
    while True:
        raw = input('\nChoose option numbers in priority order (comma-separated): ')
        try:
            indexes = [int(part.strip()) - 1 for part in raw.split(',')]
            if not indexes or len(set(indexes)) != len(indexes) or any(i < 0 or i >= len(options) for i in indexes):
                raise ValueError()
            selected = [options[i] for i in indexes]
            if len({option.doubles for option in selected}) != 1:
                print('Choose singles together or doubles together, so quantity has one clear meaning.')
                continue
            break
        except ValueError:
            print('Choose valid option numbers without duplicates.')
    doubles = selected[0].doubles
    quantity = positive_integer('How many teams per selected option? (1 team = 2 athlete tickets): ' if doubles
                                else 'How many athlete tickets per selected option? ')
    interval = positive_integer('Seconds between polls? 10–30 seconds recommended [30]: ', minimum=10, default=30)
    settings = Settings(booking, event_id, tuple(option.ticket_id for option in selected), quantity, interval)
    print('\nSelected: ' + '; '.join(option.label for option in selected))
    unit = f'{quantity} teams ({quantity * 2} athlete tickets)' if doubles else f'{quantity} athlete tickets'
    print(f'Request: {unit} per selected option. Poll every {interval} seconds.')
    print('Creates unpaid holds only. Each selected option can reserve independently; later restocks can reserve again.\nStop manually when finished.')
    return settings, selected


def main(argv=None):
    parser = argparse.ArgumentParser(description='Monitor compatible Vivenu HYROX singles and doubles entries.')
    parser.add_argument('--setup', action='store_true', help='Replace the saved event/selection interactively')
    parser.add_argument('--non-interactive', action='store_true', help='Reuse saved setup without prompts')
    parser.add_argument('--check', action='store_true', help='Read inventory using saved setup; no holds, messages or state writes')
    parser.add_argument('--data-dir', type=Path, default=Path('.hyrox-monitor'), help='Private runtime directory')
    parser.add_argument('--env-file', type=Path, default=Path('.env'), help='Private environment file')
    args = parser.parse_args(argv)
    if args.setup and (args.non_interactive or args.check):
        parser.error('--setup cannot be combined with --non-interactive or --check')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    client = HttpClient()
    config_path = args.data_dir / 'config.json'
    if args.check:
        settings = Settings.from_dict(read_json(config_path))
        catalog = Catalog(client.request(api_url(settings.event_id)), settings.event_id)
        for ticket in settings.ticket_ids:
            option = catalog.option(ticket)
            print(f'{option.label}: {catalog.stock(option, settings.quantity)} {option.unit}(s) available for requested quantity')
        return 0
    load_env(args.env_file)
    webhook, mention = discord_settings()
    with process_lock(args.data_dir / 'monitor.lock'):
        interactive = sys.stdin.isatty() and not args.non_interactive
        configure = args.setup or not config_path.exists()
        if not configure and interactive:
            configure = input('Reuse saved event, quantity and polling interval? [Y/n]: ').strip().lower() in ('n', 'no')
        if configure:
            if not interactive:
                raise MonitorError('No interactive setup available; run --setup in a terminal first')
            settings, options = setup(client)
            save_json(config_path, {**settings.to_dict(), 'options': [option.to_dict() for option in options]})
        else:
            saved = read_json(config_path)
            settings = Settings.from_dict(saved)
            if not isinstance(saved.get('options'), list):
                raise MonitorError('Saved ticket details are missing; run --setup')
            options = [Option.from_dict(item) for item in saved['options']]
            if tuple(option.ticket_id for option in options) != settings.ticket_ids:
                raise MonitorError('Saved selection is inconsistent; run --setup')
        path = args.data_dir / f'state-{settings.state_key}.json'
        monitor = Monitor(settings, options, read_state(path), path, client, webhook, mention)
        stop = threading.Event()
        def shutdown(signum, frame):
            stop.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, shutdown)
        monitor.run(stop)
    return 0


def entrypoint():
    try:
        return main()
    except (MonitorError, OSError, ValueError, EOFError) as exc:
        logging.error('%s', exc if isinstance(exc, MonitorError) else 'Configuration, input or local file error')
        return 1
    except KeyboardInterrupt:
        return 0

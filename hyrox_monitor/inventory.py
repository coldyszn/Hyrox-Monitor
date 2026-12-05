"""Discover supported race entries and evaluate complete carts without reserving."""
from dataclasses import asdict, dataclass
import html
import math
import re

from .config import validate_event_url
from .errors import MonitorError


def number(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise MonitorError('Inventory field missing or invalid')
    return value


def api_url(event_id):
    return f'https://vivenu.com/api/events/info/{event_id}?web=true'


def resolve_event(link, client):
    parsed = validate_event_url(link.strip())
    match = re.fullmatch(r'/checkout/([a-f0-9]{24})/?', parsed.path)
    if match:
        event_id = match[1]
        booking = f'{parsed.scheme}://{parsed.netloc}/checkout/{event_id}'
    else:
        page = html.unescape(client.request(link, text=True)).replace('\\/', '/')
        # Only explicit checkout links or eventId fields qualify, never arbitrary IDs.
        candidates = set(re.findall(r'/checkout/([a-f0-9]{24})', page))
        candidates.update(re.findall(r'"eventId"\s*:\s*"([a-f0-9]{24})"', page))
        if len(candidates) != 1:
            raise MonitorError('Cannot identify one event. Paste its direct /checkout/ link instead')
        event_id = candidates.pop()
        booking = f'https://vivenu.com/checkout/{event_id}'
        for candidate in re.findall(r'https://[^\s"<>]+/checkout/' + event_id, page):
            try:
                validate_event_url(candidate)
                booking = candidate
                break
            except MonitorError:
                continue
    event = client.request(api_url(event_id))
    validate_event(event, event_id)
    return event_id, booking, event


def validate_event(event, event_id):
    if not isinstance(event, dict) or event.get('_id') != event_id:
        raise MonitorError('Wrong event or unexpected inventory response')
    if event.get('useTimeSlots') is not False or event.get('seating') is not False:
        raise MonitorError('Events with seating or time slots are not supported')
    if event.get('saleStatus') not in ('onSale', 'soldOut', 'past', 'notOnSale', 'presale'):
        raise MonitorError('Unrecognized event sale status')


@dataclass(frozen=True)
class Option:
    ticket_id: str
    label: str
    members: tuple
    competition_class: str

    @property
    def doubles(self):
        return len(self.members) == 2

    @property
    def unit(self):
        return 'team' if self.doubles else 'ticket'

    def signature(self):
        return [self.competition_class, list(self.members)]

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        try:
            option = cls(data['ticket_id'], data['label'], tuple(data['members']), data['competition_class'])
            if (not isinstance(option.label, str) or not option.label
                    or not isinstance(option.competition_class, str)
                    or len(option.members) not in (1, 2)
                    or len(set(option.members)) != len(option.members)
                    or option.members[0] != option.ticket_id
                    or not all(isinstance(t, str) and re.fullmatch(r'[a-f0-9]{24}', t) for t in option.members)):
                raise ValueError()
            return option
        except (KeyError, TypeError, ValueError):
            raise MonitorError('Saved ticket details are invalid; run --setup') from None


class Catalog:
    def __init__(self, event, event_id):
        validate_event(event, event_id)
        self.event = event
        try:
            self.tickets = {t['id']: t for t in event['tickets']}
            self.categories = {c['ref']: c for c in event['categories']}
            self.groups = {g['_id']: g for g in event['groups']}
            self.automations = event['cartAutomationRules']
            if not isinstance(self.automations, list) or len(self.tickets) != len(event['tickets']):
                raise TypeError()
            for value in ('v', 'min', 'max'):
                number(event[value])
        except (KeyError, TypeError, AttributeError):
            raise MonitorError('Inventory schema is unsupported') from None

    def companions(self, ticket_id):
        result = []
        for rule in self.automations:
            if rule.get('enabled') is False:
                continue
            trigger = self.groups.get(rule.get('triggerTargetGroup'))
            if trigger is None:
                raise MonitorError('Unknown automation trigger group')
            if ticket_id not in trigger['tickets']:
                continue
            targets = rule.get('thenTargets', [])
            if (rule.get('triggerType') == 'hasBeenAdded' and rule.get('thenType') == 'chooseFrom'
                    and targets and all(t.get('thenTargetMin') == 0 for t in targets)):
                continue  # Optional paid extras are never added.
            if rule.get('triggerType') != 'hasBeenAdded' or rule.get('thenType') != 'autoAdd':
                raise MonitorError('Unsupported cart automation')
            if not targets:
                raise MonitorError('Missing companion rules')
            for target in targets:
                group = self.groups.get(target.get('thenTargetGroup'))
                if (target.get('thenTargetType') != 'ticketGroup' or target.get('thenTargetMin') != 1
                        or group is None or len(group['tickets']) != 1):
                    raise MonitorError('Unsupported companion rule')
                result.extend(group['tickets'])
        return result

    def option(self, ticket_id):
        try:
            ticket = self.tickets[ticket_id]
            if not isinstance(ticket.get('name'), str) or not ticket['name']:
                raise MonitorError('Missing ticket name')
            key = ticket.get('meta', {}).get('competition_class_matching_key', '')
            if not isinstance(key, str):
                raise MonitorError('Missing race classification')
            doubles = key.startswith('DOUBLES_')
            singles = key.startswith(('SINGLE_', 'SINGLES_', 'INDIVIDUAL_', 'ADAPTIVE_'))
            if not (doubles or singles):
                raise MonitorError('Unsupported race classification')
            if ticket.get('styleOptions', {}).get('hiddenInSelectionArea'):
                raise MonitorError('Hidden companion ticket')
            companions = self.companions(ticket_id)
            if (doubles and len(companions) != 1) or (singles and companions):
                raise MonitorError('Unsupported team structure')
            members = (ticket_id, *companions)
            if len(set(members)) != len(members):
                raise MonitorError('Cyclic companion rules')
            for member in members:
                part = self.tickets[member]
                if (part.get('meta', {}).get('competition_class_matching_key') != key
                        or part['categoryRef'] != ticket['categoryRef']):
                    raise MonitorError('Companion classification does not match')
                if part.get('ignoreForMaxAmounts') is not False:
                    raise MonitorError('Unsupported capacity rules')
                if part.get('tieredAvailability') or part.get('salesStart') or part.get('salesEnd'):
                    raise MonitorError('Scheduled or tiered ticket releases are unsupported')
                if member != ticket_id and self.companions(member):
                    raise MonitorError('Nested companion rules are unsupported')
            return Option(ticket_id, ticket['name'], members, key)
        except (KeyError, TypeError, AttributeError):
            raise MonitorError('Ticket schema is unsupported') from None

    def discover(self):
        options, unsupported = [], []
        for ticket_id, ticket in self.tickets.items():
            if ticket.get('styleOptions', {}).get('hiddenInSelectionArea'):
                continue
            try:
                options.append(self.option(ticket_id))
            except MonitorError as exc:
                unsupported.append((ticket.get('name', 'Unnamed option'), str(exc)))
        return options, unsupported

    def _rules_allow(self, ticket, counts):
        if not ticket.get('conditionalAvailability', False):
            return True
        if ticket.get('conditionalAvailabilityMode') not in ('blockCheckout', 'hide', None):
            raise MonitorError('Unsupported conditional availability mode')
        rules = ticket.get('rules')
        if not isinstance(rules, list) or not rules:
            raise MonitorError('Conditional rules missing')
        results = {'AND': [], 'OR': []}
        for rule in rules:
            kind = rule.get('concatenation')
            group = self.groups.get(rule.get('ticketGroup'))
            if kind not in results or group is None:
                raise MonitorError('Unrecognized ticket rule')
            count = sum(counts.get(t, 0) for t in group['tickets'])
            own = counts[ticket['id']]
            allowed = True
            for value, low, high in ((count, rule.get('min'), rule.get('max')),
                                    (own, rule.get('minAmountPerOrder'), rule.get('maxAmountPerOrder'))):
                if low is not None:
                    allowed = allowed and value >= number(low)
                if high is not None:
                    allowed = allowed and value <= number(high)
            results[kind].append(allowed)
        return all(results['AND']) and (not results['OR'] or any(results['OR']))

    def stock(self, option, quantity):
        """Return complete units only when the entire requested cart is valid."""
        try:
            if self.option(option.ticket_id).signature() != option.signature():
                raise MonitorError('Selected ticket structure changed; run --setup')
            parts = [self.tickets[t] for t in option.members]
            category = self.categories[parts[0]['categoryRef']]
            size = len(parts)
            total = quantity * size
            counts = dict.fromkeys(option.members, quantity)
            allowed = (self.event['saleStatus'] == 'onSale'
                       and number(self.event['min']) <= total <= number(self.event['max']))
            if category.get('maxAmountPerOrder') is not None:
                allowed = allowed and total <= number(category['maxAmountPerOrder'])
            capacities = [number(self.event['v']) // size, number(category['v']) // size]
            for ticket in parts:
                capacities.append(number(ticket['v']))
                allowed = allowed and ticket['active'] is True
                if ticket.get('maxAmountPerOrder') is not None:
                    allowed = allowed and quantity <= number(ticket['maxAmountPerOrder'])
                threshold = number(ticket.get('minAmountPerOrderRule', 0))
                if not threshold or quantity >= threshold:
                    allowed = allowed and quantity >= number(ticket.get('minAmountPerOrder', 0))
                allowed = self._rules_allow(ticket, counts) and allowed
            stock = max(0, int(min(capacities)))
            return stock if allowed and stock >= quantity else 0
        except (KeyError, TypeError, AttributeError):
            raise MonitorError('Inventory schema changed; availability is unknown') from None

"""Discord messages with restricted mentions and no optional link previews."""
from urllib.parse import urlencode


def alert_payload(item, settings, mention):
    prefix = f'<@{mention}>\n' if mention else ''
    if item.get('kind') == 'health':
        content = f'{prefix}HYROX monitor: {item["label"]}\n{item["message"]}'
    else:
        link = item.get('reservation', {}).get('link')
        if link:
            quantity = settings.quantity
            amount = f'{quantity} {item["unit"]}{"s" if quantity != 1 else ""}'
            if item['unit'] == 'team':
                amount += f' ({quantity * 2} athlete tickets)'
            detail = 'Reserved: ' + amount
        else:
            link = settings.booking_url + '?' + urlencode({'preselect': item['ticket']})
            detail = f'Available: {item["available"]} {item["unit"]}(s). Select your quantity at checkout.'
        # Escape incidental mentions from externally supplied ticket labels.
        label = item['label'].replace('@', '@\u200b')[:300]
        content = f'{prefix}{label}\n{link}\n{detail}'
    return {'content': content, 'flags': 4,
            'allowed_mentions': {'parse': [], 'users': [mention] if mention else []}}

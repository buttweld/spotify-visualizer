"""Read private stop names and optional per-stop filters from JSON."""
from dataclasses import dataclass
import json
from pathlib import Path

TRANSPORTS = {'tram', 'bus', 'regional_train', 'suburban_train', 'metro', 'train', 'ferry', 'cable_car'}

@dataclass(frozen=True)
class Stop:
    name: str
    entries: int = 4
    lines: tuple = ()
    transport: tuple = ()


def load_stops(path, default_entries=4):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise ValueError(f'Cannot read {path}: {exc}') from exc
    if not isinstance(data, dict) or not isinstance(data.get('stops'), list):
        raise ValueError('Expected an object containing a "stops" list')
    stops = []
    for item in data['stops']:
        if isinstance(item, str):
            item = {'name': item}
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not item['name'].strip():
            raise ValueError('Each stop needs a nonempty name')
        entries = item.get('entries', default_entries)
        if type(entries) is not int or not 1 <= entries <= 100:
            raise ValueError(f'{item["name"]}: entries must be between 1 and 100')
        filters = []
        for key in ('lines', 'transport'):
            values = item.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError(f'{item["name"]}: {key} must be a list of nonempty strings')
            filters.append(tuple(v.strip() for v in values))
        if set(filters[1]) - TRANSPORTS:
            raise ValueError(f'{item["name"]}: unknown transport; choose from {", ".join(sorted(TRANSPORTS))}')
        stops.append(Stop(item['name'].strip(), entries, *filters))
    return tuple(stops)

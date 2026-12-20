"""Private JSON configuration, migration and atomic local writes."""
import json
import os
from pathlib import Path
import tempfile
import threading

_MIGRATION = threading.Lock()


def compact_json(value, level=0):
    """Keep stop, schedule and preset entries on individual lines."""
    encode = lambda item: json.dumps(item, ensure_ascii=False)
    pad, child = '  '*level, '  '*(level+1)
    if isinstance(value, dict) and value:
        return '{\n' + ',\n'.join(child+encode(k)+': '+compact_json(v, level+1) for k,v in value.items())+'\n'+pad+'}'
    if isinstance(value, list) and value and any(isinstance(v, dict) for v in value):
        return '[\n'+',\n'.join(child+encode(v) for v in value)+'\n'+pad+']'
    return encode(value)


def write_text(path, value):
    """Atomically publish a private UTF-8 file; never truncate the old copy."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.'+path.name+'-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        # mkstemp creates the file as 0600 before any secrets are written.
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path, value):
    write_text(path, compact_json(value)+'\n')


def migrate_config(path):
    """Rename an existing stops.json once; never replace an existing config."""
    path = Path(path)
    if path.name != 'config.json':
        return
    legacy = path.with_name('stops.json')
    with _MIGRATION:
        if not path.exists() and legacy.exists():
            # Link creation is exclusive, including if another process migrates.
            try:
                os.link(legacy, path)
            except FileExistsError:
                return
            legacy.unlink()
            print(f'Configuration migrated: {legacy} → {path}', flush=True)


def read_config(path):
    migrate_config(path)
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('Configuration must be a JSON object')
    return data

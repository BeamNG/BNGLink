import os
import json
from pathlib import Path

VERSION = '1.1.0'
HOST = os.environ.get('BNGLINK_HOST', '127.0.0.1')
ALLOW_LAN = os.environ.get('BNGLINK_ALLOW_LAN', '').strip().lower() in ('1', 'true', 'yes', 'on')


def receiver_bind_host(allow_lan=None):
    return '0.0.0.0' if (ALLOW_LAN if allow_lan is None else allow_lan) else '127.0.0.1'


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'{name} must be an integer, got {raw!r}') from exc
    if not 0 < value <= 65535:
        raise ValueError(f'{name} must be between 1 and 65535, got {value}')
    return value


BEAMNG_PORT = _env_int('BNGLINK_BEAMNG_PORT', 6000)
RECEIVER_PORT = _env_int('BNGLINK_RECEIVER_PORT', 6001)
DISCOVERY_PORT = _env_int('BNGLINK_DISCOVERY_PORT', 6002)
TAKES_DIR = os.environ.get('BNGLINK_TAKES_DIR') or str(Path.home() / 'BNGLink' / 'takes')
PREFS_PATH = Path(os.environ.get('BNGLINK_PREFS_PATH') or (Path.home() / 'BNGLink' / 'prefs.json'))


def beamng_addr():
    return HOST, BEAMNG_PORT


def default_takes_dir():
    return TAKES_DIR


_prefs = None


def _load_prefs_file():
    try:
        with PREFS_PATH.open('r', encoding='utf-8') as file:
            return json.load(file)
    except (OSError, ValueError):
        return {}


def _read_prefs():
    global _prefs
    if _prefs is None:
        _prefs = _load_prefs_file()
    return _prefs


def _write_prefs(data):
    try:
        PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with PREFS_PATH.open('w', encoding='utf-8') as file:
            json.dump(data, file, indent=2, sort_keys=True)
    except OSError:
        pass


def get_pref(scope, key, default=None):
    return _read_prefs().get(scope, {}).get(key, default)


def set_pref(scope, key, value):
    global _prefs
    # Reload from disk before writing so concurrent Blender/UE5/Python processes don't clobber each other's scope.
    _prefs = _load_prefs_file()
    scope_values = _prefs.setdefault(scope, {})
    if scope_values.get(key) == value:
        return
    scope_values[key] = value
    _write_prefs(_prefs)

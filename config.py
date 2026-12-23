import os
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def load_env():
    env_file = ROOT / '.env'
    if not env_file.is_file():
        return
    process_selected_postgres = 'MGSA_DB' in os.environ and 'MGSA_TEST_SQLITE' not in os.environ
    for line in env_file.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if os.environ.get('MGSA_TEST_MODE') == '1' and key.startswith('HIK_'):
            continue
        if key == 'MGSA_TEST_SQLITE' and process_selected_postgres:
            continue
        value = value.strip()
        if value[:1] in ('"', "'") and value[-1:] == value[:1]:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def sqlite_path():
    value = os.environ.get('MGSA_TEST_SQLITE')
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    resolved = str(path.resolve())
    os.environ['MGSA_TEST_SQLITE'] = resolved
    return resolved

import os
import re
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
IS_DISPOSABLE_TEST = (
    os.environ.get('MGSA_TEST_MODE') == '1'
    and re.fullmatch(r'mgsa_test_[a-f0-9]{12}', os.environ.get('MGSA_DB', '')) is not None
)
TEST_EVENTS_DIR = os.environ.get('MGSA_EVENTS_DIR') if IS_DISPOSABLE_TEST else None
EVENTS_DIR = Path(TEST_EVENTS_DIR).resolve() if TEST_EVENTS_DIR else BASE_DIR / 'events'
_PHOTO_PATH = re.compile(r'^events/([A-Za-z0-9_-]+\.jpg)$')
_EVENT_ID = re.compile(r'^[A-Za-z0-9_-]+$')


def ensure_events_dir():
    EVENTS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    return EVENTS_DIR.resolve()


def event_snapshot_path(event_id):
    if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
        raise ValueError('Invalid event identifier for snapshot')
    return f'events/{event_id}.jpg'


def _resolved_path(relative_path):
    if not isinstance(relative_path, str):
        return None
    match = _PHOTO_PATH.fullmatch(relative_path)
    if not match:
        return None
    root = ensure_events_dir()
    candidate = (root / match.group(1)).resolve()
    if candidate.parent != root:
        return None
    return candidate


def read_event_snapshot(relative_path):
    path = _resolved_path(relative_path)
    if path is None or not path.is_file():
        return None
    return path.read_bytes()


def store_first_event_snapshot(event_id, photo_bytes):
    data = bytes(photo_bytes)
    if not data or len(data) > 5 * 1024 * 1024 or not data.startswith(b'\xff\xd8'):
        raise ValueError('Invalid JPEG event snapshot')

    relative_path = event_snapshot_path(event_id)
    destination = _resolved_path(relative_path)
    if destination is None:
        raise ValueError('Invalid event snapshot path')
    ensure_events_dir()
    try:
        fd = os.open(str(destination), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return relative_path, False
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        try:
            destination.unlink()
        except FileNotFoundError:
            pass
        raise
    return relative_path, True


ensure_events_dir()

import os
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parent
USERS_DIR = Path(os.environ.get('MGSA_USERS_DIR', ROOT / 'users')).resolve()
_PHOTO_PATH = re.compile(r'^users/([A-Za-z0-9_-]+\.jpg)$')
_SAFE_COMPONENT = re.compile(r'[^A-Za-z0-9_-]+')


def ensure_users_dir():
    USERS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    return USERS_DIR.resolve()


def profile_photo_path(person_id, reference):
    safe_id = _SAFE_COMPONENT.sub('_', str(person_id or '')).strip('_-')
    if not safe_id:
        raise ValueError('Invalid person identifier for profile photo')
    safe_ref = _SAFE_COMPONENT.sub('_', str(reference or '')).strip('_-')[:64]
    filename = f'{safe_ref or "person"}_{safe_id}.jpg'
    return f'users/{filename}'


def _resolved_path(relative_path):
    if not isinstance(relative_path, str):
        return None
    match = _PHOTO_PATH.fullmatch(relative_path)
    if not match:
        return None
    root = ensure_users_dir()
    candidate = (root / match.group(1)).resolve()
    if candidate.parent != root:
        return None
    return candidate


def profile_photo_exists(relative_path):
    path = _resolved_path(relative_path)
    return path is not None and path.is_file()


def is_safe_profile_photo_path(relative_path):
    return _resolved_path(relative_path) is not None


def read_profile_photo(relative_path):
    path = _resolved_path(relative_path)
    if path is None or not path.is_file():
        return None
    return path.read_bytes()


def store_first_profile_photo(person_id, reference, photo_bytes, relative_path=None):
    data = bytes(photo_bytes)
    if not data or len(data) > 5 * 1024 * 1024 or not data.startswith(b'\xff\xd8'):
        raise ValueError('Invalid JPEG profile photo')

    relative_path = relative_path or profile_photo_path(person_id, reference)
    destination = _resolved_path(relative_path)
    if destination is None:
        raise ValueError('Invalid profile photo path')
    ensure_users_dir()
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


ensure_users_dir()

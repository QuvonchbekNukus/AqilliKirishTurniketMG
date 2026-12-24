import datetime as dt
import json
import os
import re
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests
from requests.auth import HTTPDigestAuth

from config import load_env

load_env()

import hikvision
from db import database, ensure_system_records, init_db, uid
from event_snapshots import store_first_event_snapshot
from people_photos import read_profile_photo

TZ = ZoneInfo("Asia/Tashkent")
_SYNCED_PEOPLE = {}
_SYNCED_PEOPLE_LOCK = threading.Lock()

HIK_USER = os.environ.get("HIK_USER", "admin")
HIK_PASSWORD = os.environ.get("HIK_PASSWORD", "")


def _environment_terminal(direction):
    prefix = "HIK_ENTRY" if direction == "entry" else "HIK_EXIT"
    ip = os.environ.get(f"{prefix}_IP", "192.168.1.64" if direction == "entry" else "")
    if not ip:
        return None
    return {
        "name": "Kirish terminali" if direction == "entry" else "Chiqish terminali",
        "ip": ip,
        "port": int(os.environ.get(f"{prefix}_PORT", "80")),
        "direction": direction,
        "username": HIK_USER,
        "password": HIK_PASSWORD,
    }


# Yuz tanilgan va tanilmagan asosiy subEventType/minorEventType kodlari (DS-K1TA70MI-T / DS-K1T341CMF)
FACE_OK_MINORS = {75}                                 # Yuz muvaffaqiyatli tanildi
FACE_FAIL_MINORS = {76, 102, 104, 25, 77, 153, 181}   # Yuz tanilmadi / ruxsat yo'q / niqob yoki harorat rad


def _get_system_user_id(d):
    return ensure_system_records(d)


def _get_or_register_device_id(d, terminal):
    if terminal.get("device_id"):
        return terminal["device_id"]
    row = d.one(
        """SELECT v.id FROM devices v
           JOIN device_details m ON m.device_id = v.id
           WHERE m.ip = ? AND m.port = ?""",
        (terminal["ip"], terminal["port"]),
    )
    return row["id"] if row else None


def _load_terminals():
    with database() as d:
        rows = d.all(
            """SELECT v.id AS device_id,v.label,m.ip,m.port,m.position,m.username,m.password
               FROM device_details m
               JOIN devices v ON v.id=m.device_id
               WHERE m.position IN (1,-1) AND COALESCE(m.ip,'')<>''
               ORDER BY CASE WHEN m.position=1 THEN 0 ELSE 1 END,v.label"""
        )

    terminals = []
    configured_directions = set()
    for row in rows:
        direction = "exit" if row["position"] == -1 else "entry"
        fallback = _environment_terminal(direction)
        terminals.append({
            "device_id": row["device_id"],
            "name": row["label"] or ("Kirish terminali" if direction == "entry" else "Chiqish terminali"),
            "ip": str(row["ip"]).strip(),
            "port": int(row["port"] or (fallback["port"] if fallback else 80)),
            "direction": direction,
            "username": row["username"] or HIK_USER,
            "password": row["password"] or HIK_PASSWORD,
        })
        configured_directions.add(direction)

    for direction in ("entry", "exit"):
        if direction not in configured_directions:
            fallback = _environment_terminal(direction)
            if fallback:
                terminals.append(fallback)
    return terminals


def _person_sync_is_current(device_id, ref, updated_at):
    if not device_id:
        return False
    with _SYNCED_PEOPLE_LOCK:
        return (device_id, ref, updated_at) in _SYNCED_PEOPLE


def _person_sync_was_tracked(device_id, ref):
    if not device_id:
        return False
    with _SYNCED_PEOPLE_LOCK:
        return any(key[:2] == (device_id, ref) for key in _SYNCED_PEOPLE)


def _remember_synced_person(device_id, ref, updated_at):
    if not device_id:
        return
    with _SYNCED_PEOPLE_LOCK:
        key_prefix = (device_id, ref)
        for key in list(_SYNCED_PEOPLE):
            if key[:2] == key_prefix:
                del _SYNCED_PEOPLE[key]
        _SYNCED_PEOPLE[(device_id, ref, updated_at)] = True


def _has_valid_permit(d, person_id):
    today_str = dt.datetime.now(TZ).date().isoformat()
    row = d.one(
        """SELECT id FROM permits
           WHERE person_id = ? AND revoked = 0
             AND starts_on <= ? AND ends_on >= ?
           LIMIT 1""",
        (person_id, today_str, today_str),
    )
    return row is not None


def _extract_jpeg(raw_bytes):
    start = raw_bytes.find(b"\xff\xd8")
    end = raw_bytes.find(b"\xff\xd9", start + 2) if start != -1 else -1
    if start != -1 and end != -1:
        return raw_bytes[start : end + 2]
    return None


def _capture_camera_snapshot(terminal):
    """AlertStream rasm yubormasa, doimiy RTSP bufferidan kadr oladi."""
    frame_buffer = terminal.get("frame_buffer")
    if frame_buffer is None:
        frame_buffer = hikvision.get_rtsp_frame_buffer(
            terminal["ip"],
            terminal["username"],
            terminal["password"],
            port=terminal["port"],
        )
        terminal["frame_buffer"] = frame_buffer
    return frame_buffer.get_latest_jpeg()


class MultipartParser:
    def __init__(self, boundary, max_buffer=4 * 1024 * 1024):
        self.marker = b'--' + boundary.encode('ascii')
        self.buffer = bytearray()
        self.max_buffer = max_buffer

    def feed(self, chunk):
        self.buffer.extend(chunk)
        parts = []
        while True:
            start = self.buffer.find(self.marker)
            if start < 0:
                if len(self.buffer) > len(self.marker) + 4:
                    del self.buffer[:-len(self.marker) - 4]
                break
            if start:
                del self.buffer[:start]
            cursor = len(self.marker)
            if len(self.buffer) < cursor + 2:
                break
            if self.buffer[cursor:cursor + 2] == b'--':
                self.buffer.clear()
                break
            if self.buffer[cursor:cursor + 2] == b'\r\n':
                cursor += 2
            elif self.buffer[cursor:cursor + 1] == b'\n':
                cursor += 1
            else:
                del self.buffer[:cursor]
                continue
            header_end = self.buffer.find(b'\r\n\r\n', cursor)
            separator_size = 4
            if header_end < 0:
                header_end = self.buffer.find(b'\n\n', cursor)
                separator_size = 2
            if header_end < 0:
                break
            headers = {}
            for line in bytes(self.buffer[cursor:header_end]).decode('latin-1').splitlines():
                if ':' in line:
                    key, value = line.split(':', 1)
                    headers[key.strip().lower()] = value.strip()
            body_start = header_end + separator_size
            boundary_at = self.buffer.find(self.marker, body_start)
            if boundary_at < 0:
                break
            body_end = boundary_at
            if self.buffer[max(body_start, body_end - 2):body_end] == b'\r\n':
                body_end -= 2
            elif self.buffer[max(body_start, body_end - 1):body_end] == b'\n':
                body_end -= 1
            parts.append((headers, bytes(self.buffer[body_start:body_end])))
            del self.buffer[:boundary_at]
        if len(self.buffer) > self.max_buffer:
            raise ValueError('Hikvision multipart part exceeded 4 MiB')
        return parts


def _xml_value(element):
    result = {}
    for child in element:
        key = child.tag.rsplit('}', 1)[-1]
        value = _xml_value(child) if len(child) else (child.text or '').strip()
        if key in result:
            if not isinstance(result[key], list):
                result[key] = [result[key]]
            result[key].append(value)
        else:
            result[key] = value
    return result if result else (element.text or '').strip()


def parse_alert_part(headers, body):
    content_type = headers.get('content-type', '').lower()
    if 'image/' in content_type or body.startswith(b'\xff\xd8'):
        return None, _extract_jpeg(body)
    if 'json' in content_type or body.lstrip().startswith(b'{'):
        value = json.loads(body.decode('utf-8-sig'))
        if not isinstance(value, dict):
            raise ValueError('Hikvision event JSON must be an object')
        return value, None
    if 'xml' in content_type or body.lstrip().startswith(b'<'):
        root = ET.fromstring(body)
        return _xml_value(root), None
    return None, None


def _parse_boundary(content_type):
    match = re.search(r'(?:^|;)\s*boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    return (match.group(1) or match.group(2)) if match else None


def _fallback_payloads(buffer):
    payloads = []
    while buffer:
        starts = [i for i in (buffer.find(b'{'), buffer.find(b'<EventNotificationAlert')) if i >= 0]
        if not starts:
            return payloads, buffer[-128:]
        start = min(starts)
        if buffer[start:start + 1] == b'{':
            try:
                value, end = json.JSONDecoder().raw_decode(buffer[start:].decode('utf-8', errors='strict'))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return payloads, buffer[start:]
            if isinstance(value, dict):
                payloads.append(value)
            buffer = buffer[start + len(buffer[start:].decode('utf-8')[:end].encode('utf-8')):]
        else:
            closing = b'</EventNotificationAlert>'
            end = buffer.find(closing, start)
            if end < 0:
                return payloads, buffer[start:]
            end += len(closing)
            root = ET.fromstring(buffer[start:end])
            payloads.append(_xml_value(root))
            buffer = buffer[end:]
    return payloads, b''


_SEEN_SERIALS = {}
_SEEN_TTL = 120
_SEEN_LOCK = threading.Lock()
_PENDING_ACCESS_LOGS = {}
_PENDING_ACCESS_LOCK = threading.Lock()
_LOCK_OPEN_TTL = 6.0
_OPEN_SIGNAL_DEDUPE_TTL = 2.0
_LAST_FACE_EVENT_TIME = {}
_LAST_OPEN_SIGNAL = {}
_SIGNAL_STATE_LOCK = threading.Lock()
_LAST_DOOR_OPEN_AT = {}
_LAST_DOOR_OPEN_LOCK = threading.Lock()
_DOOR_OPEN_COOLDOWN = 2.5


def _terminal_key(terminal):
    return terminal.get("device_id") or (terminal["ip"], terminal["port"])


def _event_sub_type(event_data):
    ac = event_data.get("AccessControllerEvent") or {}
    value = ac.get("subEventType")
    if value is None:
        value = ac.get("minorEventType")
    if value is None:
        value = event_data.get("subEventType", event_data.get("minorEventType"))
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _is_open_signal(event_data):
    ac = event_data.get("AccessControllerEvent") or {}
    sub_type = _event_sub_type(event_data)
    if sub_type == 21:
        return True
    major = ac.get("majorEventType")
    if major is None:
        major = event_data.get("majorEventType")
    try:
        major = int(major) if major is not None else None
    except (TypeError, ValueError):
        return False
    verify_mode = str(ac.get("currentVerifyMode") or event_data.get("currentVerifyMode") or "").lower()
    return major == 5 and (
        sub_type == 1024 or (verify_mode == "invalid" and sub_type != 75)
    )


def _stream_seen_key(terminal, event_data):
    ac = event_data.get("AccessControllerEvent") or {}
    serial_no = ac.get("serialNo")
    if serial_no is None:
        return None
    return (_terminal_key(terminal), str(serial_no))


def _log_access_controller_event(terminal, event_data):
    if terminal.get("ip") != "10.10.50.169":
        return
    ac = event_data.get("AccessControllerEvent")
    if not isinstance(ac, dict):
        return
    fields = (
        "majorEventType",
        "subEventType",
        "employeeNoString",
        "name",
        "currentVerifyMode",
    )
    payload = {
        key: ac.get(key) if ac.get(key) is not None else event_data.get(key)
        for key in fields
    }
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _claim_seen_serial(seen_key, now_mono):
    if seen_key is None:
        return True
    with _SEEN_LOCK:
        for old_key, seen_at in list(_SEEN_SERIALS.items()):
            if now_mono - seen_at > _SEEN_TTL:
                del _SEEN_SERIALS[old_key]
        if seen_key in _SEEN_SERIALS:
            return False
        _SEEN_SERIALS[seen_key] = now_mono
        return True


def _is_seen_serial(seen_key, now_mono):
    if seen_key is None:
        return False
    with _SEEN_LOCK:
        for old_key, seen_at in list(_SEEN_SERIALS.items()):
            if now_mono - seen_at > _SEEN_TTL:
                del _SEEN_SERIALS[old_key]
        return seen_key in _SEEN_SERIALS


def _release_seen_serial(seen_key):
    if seen_key is not None:
        with _SEEN_LOCK:
            _SEEN_SERIALS.pop(seen_key, None)


def _claim_door_open(terminal):
    device_id = _terminal_key(terminal)
    now_mono = time.monotonic()
    with _LAST_DOOR_OPEN_LOCK:
        previous = _LAST_DOOR_OPEN_AT.get(device_id)
        if previous is not None and now_mono - previous < _DOOR_OPEN_COOLDOWN:
            return None
        _LAST_DOOR_OPEN_AT[device_id] = now_mono
    return now_mono


def _release_door_open_claim(terminal, claimed_at):
    if claimed_at is None:
        return
    device_id = _terminal_key(terminal)
    with _LAST_DOOR_OPEN_LOCK:
        if _LAST_DOOR_OPEN_AT.get(device_id) == claimed_at:
            _LAST_DOOR_OPEN_AT.pop(device_id, None)


def _run_stream_event(terminal, event_data, snapshot_bytes, seen_key, door_claim):
    try:
        handle_event(
            terminal, event_data, snapshot_bytes,
            live_stream=True, serial_claimed=True,
        )
    except Exception:
        _release_seen_serial(seen_key)
        _release_door_open_claim(terminal, door_claim)
        print(f"[EVENT ISHLOV XATO] {terminal['name']}; serialNo={seen_key}", flush=True)
        traceback.print_exc()


def _dispatch_stream_event(terminal, event_data, snapshot_bytes=None):
    seen_key = _stream_seen_key(terminal, event_data)
    if not _claim_seen_serial(seen_key, time.monotonic()):
        print(f"[DUPLIKAT] {terminal['name']}: serialNo={seen_key[1]}", flush=True)
        return None

    if terminal.get("direction") == "exit" and _event_sub_type(event_data) == 75:
        worker = threading.Thread(
            target=_run_stream_event,
            args=(terminal, event_data, snapshot_bytes, seen_key, None),
            daemon=True,
            name=f"exit-face-event-{terminal['name']}",
        )
        try:
            worker.start()
        except RuntimeError:
            _release_seen_serial(seen_key)
            raise
        return None

    if _is_open_signal(event_data):
        door_claim = _claim_door_open(terminal)
        if door_claim is None:
            print(
                f"[DUPLIKAT] {terminal['name']}: "
                f"{_DOOR_OPEN_COOLDOWN:g} soniyalik ochilish cooldown",
                flush=True,
            )
            return None
        worker = threading.Thread(
            target=_run_stream_event,
            args=(terminal, event_data, snapshot_bytes, seen_key, door_claim),
            daemon=True,
            name=f"door-event-{terminal['name']}",
        )
        try:
            worker.start()
        except RuntimeError:
            _release_seen_serial(seen_key)
            _release_door_open_claim(terminal, door_claim)
            raise
        return None

    try:
        return handle_event(
            terminal, event_data, snapshot_bytes,
            live_stream=True, serial_claimed=True,
        )
    except Exception:
        _release_seen_serial(seen_key)
        raise


def _event_datetime(value):
    parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def _emit_access_log(payload):
    print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)


def _remove_pending_log(entry):
    entries = _PENDING_ACCESS_LOGS.get(entry["terminal_key"], [])
    if entry in entries:
        entries.remove(entry)
    if not entries:
        _PENDING_ACCESS_LOGS.pop(entry["terminal_key"], None)


def _expire_pending_log(entry):
    payload = None
    with _PENDING_ACCESS_LOCK:
        if entry["emitted"]:
            return
        remaining = _LOCK_OPEN_TTL - (time.monotonic() - entry["created"])
        if remaining > 0:
            timer = threading.Timer(remaining, _expire_pending_log, args=(entry,))
            timer.daemon = True
            entry["timer"] = timer
            timer.start()
            return
        entry["emitted"] = True
        entry["timer"].cancel()
        entry["payload"]["eshik_ochildi"] = False
        payload = entry["payload"]
        _remove_pending_log(entry)
    _emit_access_log(payload)


def _queue_access_log(terminal, payload, allow_open, event_time):
    entry = {
        "terminal_key": _terminal_key(terminal),
        "created": time.monotonic(),
        "event_time": event_time,
        "payload": payload,
        "allow_open": allow_open,
        "emitted": False,
        "timer": None,
    }
    with _PENDING_ACCESS_LOCK:
        _PENDING_ACCESS_LOGS.setdefault(entry["terminal_key"], []).append(entry)
        timer = threading.Timer(_LOCK_OPEN_TTL, _expire_pending_log, args=(entry,))
        timer.daemon = True
        entry["timer"] = timer
        timer.start()
    return entry


def _confirm_pending_access(terminal, event_time):
    now_mono = time.monotonic()
    payload = None
    with _PENDING_ACCESS_LOCK:
        entries = _PENDING_ACCESS_LOGS.get(_terminal_key(terminal), [])
        eligible = [
            item for item in entries
            if item["allow_open"] and not item["emitted"]
            and now_mono - item["created"] <= _LOCK_OPEN_TTL
            and 0 <= (event_time - item["event_time"]).total_seconds() <= _LOCK_OPEN_TTL
        ]
        if eligible:
            entry = max(eligible, key=lambda item: item["created"])
            entry["emitted"] = True
            entry["payload"]["eshik_ochildi"] = True
            entry["timer"].cancel()
            payload = entry["payload"]
            _remove_pending_log(entry)
    if payload is not None:
        _emit_access_log(payload)
        return True
    return False


def _remember_seen_serial(seen_key, now_mono):
    if seen_key is None:
        return
    with _SEEN_LOCK:
        _SEEN_SERIALS[seen_key] = now_mono
        if len(_SEEN_SERIALS) > 5000:
            oldest = sorted(_SEEN_SERIALS.items(), key=lambda item: item[1])[:1000]
            for old_key, _ in oldest:
                del _SEEN_SERIALS[old_key]


def _has_recent_face_event(terminal, event_time):
    key = _terminal_key(terminal)
    with _SIGNAL_STATE_LOCK:
        last_face = _LAST_FACE_EVENT_TIME.get(key)
        if last_face is None:
            return False
        age = (event_time - last_face).total_seconds()
        if age < 0 or age > _LOCK_OPEN_TTL:
            _LAST_FACE_EVENT_TIME.pop(key, None)
            return False
        return True


def _consume_platform_open_suppression(terminal):
    current_time = int(time.time())
    try:
        with database() as d:
            d.write('DELETE FROM door_open_suppressions WHERE expires_at<=?', (current_time,))
            row = d.one(
                """DELETE FROM door_open_suppressions
                   WHERE ip=? AND port=? AND expires_at>?
                   RETURNING event_id""",
                (terminal["ip"], terminal["port"], current_time),
            )
        return row is not None
    except Exception:
        print(
            f"[OPEN MARKER XATO] {terminal['name']}: suppress marker tekshirib bo'lmadi; "
            "event qaydini davom ettiramiz",
            flush=True,
        )
        traceback.print_exc()
        return False


def _paired_open_signal(terminal, signal_kind, now_mono):
    key = _terminal_key(terminal)
    with _SIGNAL_STATE_LOCK:
        previous = _LAST_OPEN_SIGNAL.get(key)
        if previous and now_mono - previous["time"] <= _OPEN_SIGNAL_DEDUPE_TTL and previous["kind"] != signal_kind:
            _LAST_OPEN_SIGNAL[key] = {"time": now_mono, "kind": signal_kind}
            return True
        _LAST_OPEN_SIGNAL[key] = {"time": now_mono, "kind": signal_kind}
        return False


def _temperature_value(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def _record_domophone_open_event(terminal, event_data, event_time, minor_code, snapshot_bytes=None):
    ac = event_data.get("AccessControllerEvent") or {}
    temperature = _temperature_value(ac.get("currTemperature", ac.get("temperature")))
    temperature_value = temperature if isinstance(temperature, (int, float)) else None
    event_id = uid()
    ts_us = int(event_time.timestamp() * 1_000_000)
    with database() as d:
        system_user_id = _get_system_user_id(d)
        device_id = _get_or_register_device_id(d, terminal)
        person = None
        employee_no = str(ac.get("employeeNoString") or "").strip()
        if employee_no:
            person = d.one(
                "SELECT id,full_name,reference FROM people WHERE reference=? ORDER BY active DESC LIMIT 1",
                (employee_no,),
            )
        person_id = person["id"] if person else None
        person_name = person["full_name"] if person else "Noma'lum shaxs"
        position = None
        if device_id:
            detail = d.one("SELECT position FROM device_details WHERE device_id=?", (device_id,))
            position = detail["position"] if detail else None
        direction = "exit" if position == -1 or terminal.get("direction") == "exit" else "entry"
        note = "Domofon orqali eshik ochildi"
        if temperature_value is not None:
            note += f"; Harorat: {temperature_value}°C"
        d.write(
            """INSERT INTO events
               (id,person_id,direction,state,note,created_at,created_by)
               VALUES (?,?,?,'recorded',?,?,?)""",
            (event_id, person_id, direction, note, ts_us, system_user_id),
        )
        d.write(
            """INSERT INTO event_meta
               (event_id,device_id,minor_code,snapshot,snapshot_path,temperature)
               VALUES (?,?,?,?,?,?)""",
            (event_id, device_id, minor_code, None, None, temperature_value),
        )

    image = None
    try:
        frame_buffer = terminal.get("frame_buffer")
        if frame_buffer is None:
            frame_buffer = hikvision.get_rtsp_frame_buffer(
                terminal["ip"],
                terminal["username"],
                terminal["password"],
                port=terminal["port"],
            )
            terminal["frame_buffer"] = frame_buffer
        image = frame_buffer.get_latest_jpeg()
    except Exception:
        print(f"[DOMOFON SNAPSHOT XATO] {terminal['name']}; event_id={event_id}", flush=True)
        traceback.print_exc()
    if not image and snapshot_bytes:
        image = bytes(snapshot_bytes)

    snapshot_path = None
    if image:
        try:
            snapshot_path, _ = store_first_event_snapshot(event_id, bytes(image))
            with database() as d:
                d.write(
                    "UPDATE event_meta SET snapshot=?,snapshot_path=? WHERE event_id=?",
                    (bytes(image), snapshot_path, event_id),
                )
        except Exception:
            snapshot_path = None
            print(f"[DOMOFON RASM SAQLASH XATO] event_id={event_id}", flush=True)
            traceback.print_exc()
    else:
        print(f"[SNAPSHOT XATO] event_id={event_id}: kamera JPEG qaytarmadi", flush=True)

    if snapshot_path:
        note = "Domofon orqali eshik ochildi (terminaldan rasm olindi)"
    elif image:
        note = "Domofon orqali eshik ochildi (rasm faylga/bazaga bog'lanmadi)"
    else:
        note = "Domofon orqali eshik ochildi (terminaldan rasm olinmadi)"
    if temperature_value is not None:
        note += f"; Harorat: {temperature_value}°C"
    try:
        with database() as d:
            d.write("UPDATE events SET note=? WHERE id=?", (note, event_id))
    except Exception:
        print(f"[EVENT IZOHINI YANGILASH XATO] event_id={event_id}", flush=True)
        traceback.print_exc()

    log_entry = {
        "holat": "domofon orqali eshik ochildi",
        "name": person_name,
        "vaqt": event_data.get("dateTime") or event_time.isoformat(),
        "eshik_ochildi": True,
        "rasm_saqlandi": bool(snapshot_path),
        "rasm_yoli": snapshot_path,
    }
    if temperature_value is not None:
        log_entry["harorat"] = temperature_value
    log_entry["event_id"] = event_id
    print(json.dumps(log_entry, ensure_ascii=False), flush=True)
    return event_id


def _save_event_snapshot(event_id, snapshot_bytes):
    try:
        snapshot_bytes = bytes(snapshot_bytes)
        with database() as d:
            row = d.one(
                """SELECT e.state,e.direction,p.reference,em.snapshot,em.snapshot_path
                   FROM event_meta em
                   JOIN events e ON e.id=em.event_id
                   LEFT JOIN people p ON p.id=e.person_id
                   WHERE em.event_id=?""",
                (event_id,),
            )
            if not row:
                raise RuntimeError("event_meta row not found")
            if row["snapshot"] is not None and row["snapshot_path"] is not None:
                return
            snapshot_path = None
            if row["direction"] == "exit" or (
                row["state"] == "review" and row["reference"] is None
            ):
                try:
                    image = bytes(row["snapshot"]) if row["snapshot"] is not None else snapshot_bytes
                    snapshot_path, _ = store_first_event_snapshot(event_id, image)
                except Exception as e:
                    print(f"[SNAPSHOT FAYL XATO] event_id={event_id}: {type(e).__name__}: {e}")
            updated = d.write(
                """UPDATE event_meta SET snapshot=COALESCE(snapshot,?),
                   snapshot_path=COALESCE(snapshot_path,?) WHERE event_id=?""",
                (snapshot_bytes, snapshot_path, event_id),
            )
            if not updated and not d.one("SELECT event_id FROM event_meta WHERE event_id=?", (event_id,)):
                raise RuntimeError("event_meta row not found")
    except Exception as e:
        print(f"[SNAPSHOT DB XATO] event_id={event_id}: {type(e).__name__}: {e}")
        traceback.print_exc()


def _capture_snapshot_after_stream(terminal, event_id):
    deadline = time.monotonic() + (0.0 if terminal.get("direction") == "exit" else 1.0)
    try:
        while time.monotonic() < deadline:
            with database() as d:
                row = d.one("SELECT snapshot FROM event_meta WHERE event_id=?", (event_id,))
            if row and row["snapshot"]:
                return
            time.sleep(0.1)
        snapshot = _capture_camera_snapshot(terminal)
        if snapshot:
            _save_event_snapshot(event_id, snapshot)
        else:
            print(f"[SNAPSHOT XATO] {terminal['name']}: event_id={event_id} uchun snapshot topilmadi")
    except Exception as e:
        print(f"[SNAPSHOT XATO] {terminal['name']} event_id={event_id}: {type(e).__name__}: {e}")
        traceback.print_exc()


def handle_event(terminal, event_data, snapshot_bytes=None, live_stream=False, serial_claimed=False):
    ac = event_data.get("AccessControllerEvent") or {}
    if not isinstance(ac, dict):
        raise ValueError('AccessControllerEvent payload is not an object')
    is_exit_terminal = terminal.get("direction") == "exit"
    sub_type = _event_sub_type(event_data)
    if sub_type == 22:
        return None

    seen_key = _stream_seen_key(terminal, event_data)
    now_mono = time.monotonic()
    if not serial_claimed and _is_seen_serial(seen_key, now_mono):
        serial_no = seen_key[1] if seen_key else None
        print(f"[DUPLIKAT] {terminal['name']}: serialNo={serial_no}", flush=True)
        return

    ev_time_str = event_data.get("dateTime") or ""
    event_time = dt.datetime.now(TZ)
    if ev_time_str:
        try:
            event_time = _event_datetime(ev_time_str)
            age = (dt.datetime.now(TZ) - event_time).total_seconds()
            if abs(age) > 60:
                if live_stream:
                    print(
                        f"[SOAT FARQI] {terminal['name']}: terminal va server vaqti "
                        f"{int(age)} soniya farq qiladi; jonli event tashlab yuborilmaydi",
                        flush=True,
                    )
                    event_time = dt.datetime.now(TZ)
                else:
                    print(f"[ESKI] O'tkazildi: {ev_time_str} (farq={int(age)}s) | {ac.get('name','')}")
                    return
        except (TypeError, ValueError):
            print(f"[VAQT XATO] {terminal['name']}: dateTime={ev_time_str!r}; joriy vaqt qo'llanadi")

    event_state = str(event_data.get("eventState", ac.get("eventState", "active"))).lower()
    if event_state not in ("active", "1", "true"):
        print(f"[EVENT SKIP] {terminal['name']}: eventState={event_state}")
        return

    major = ac.get("majorEventType")
    if major is None:
        major = event_data.get("majorEventType")
    try:
        major_value = int(major) if major is not None else None
        if (
            major_value is not None
            and major_value != 5
            and sub_type != 21
            and not is_exit_terminal
        ):
            return
    except (TypeError, ValueError):
        print(f"[EVENT XATO] {terminal['name']}: noto'g'ri majorEventType={major!r}")
        if not is_exit_terminal:
            return
        major_value = None

    if sub_type == 75:
        with _SIGNAL_STATE_LOCK:
            _LAST_FACE_EVENT_TIME[_terminal_key(terminal)] = event_time

    verify_mode = str(ac.get("currentVerifyMode") or event_data.get("currentVerifyMode") or "").lower()
    signal_kind = None
    if sub_type == 21:
        signal_kind = "lock_open"
    elif major_value == 5 and (sub_type == 1024 or (verify_mode == "invalid" and sub_type != 75)):
        signal_kind = "remote_open"
    if signal_kind:
        pending_face_open = _confirm_pending_access(terminal, event_time)
        platform_open = _consume_platform_open_suppression(terminal)
        recent_face = _has_recent_face_event(terminal, event_time)
        paired_signal = _paired_open_signal(terminal, signal_kind, now_mono)
        if pending_face_open or recent_face or platform_open or paired_signal:
            _remember_seen_serial(seen_key, now_mono)
            return None
        try:
            minor_code = int(sub_type) if sub_type is not None else None
        except (TypeError, ValueError):
            minor_code = None
        event_id = _record_domophone_open_event(
            terminal, event_data, event_time, minor_code, snapshot_bytes=snapshot_bytes,
        )
        _remember_seen_serial(seen_key, now_mono)
        return event_id

    emp_no = str(ac.get("employeeNoString") or "").strip()
    name_hint = str(ac.get("name") or "").strip()

    temp = ac.get("currTemperature")
    if temp is None:
        temp = ac.get("temperature")
    temp = _temperature_value(temp)
    mask = ac.get("mask")
    extra_info = []
    if temp is not None:
        extra_info.append(f"harorat={temp}°C")
    if mask is not None:
        extra_info.append(f"niqob={mask}")
    extra_str = (" | " + ", ".join(extra_info)) if extra_info else ""

    if (
        not emp_no
        and sub_type not in FACE_OK_MINORS
        and sub_type not in FACE_FAIL_MINORS
        and not is_exit_terminal
    ):
        return

    ts_us = int(event_time.timestamp() * 1_000_000)
    direction = "exit" if is_exit_terminal else "entry"
    if not is_exit_terminal:
        attendance = str(ac.get("attendanceStatus") or "").replace('_', '').lower()
        if attendance in ("checkout", "breakout", "leave", "out"):
            direction = "exit"
        elif attendance in ("checkin", "breakin", "arrive", "in"):
            direction = "entry"

    with database() as d:
        sys_user_id = _get_system_user_id(d)
        device_id = _get_or_register_device_id(d, terminal)
        person = None
        if emp_no:
            person = d.one(
                "SELECT id, full_name, reference, active FROM people WHERE reference=? ORDER BY active DESC LIMIT 1",
                (emp_no,),
            )

    is_known = bool(person and person["active"] == 1)
    exit_door_opened = False
    exit_open_error = None
    if is_exit_terminal and is_known and sub_type == 75:
        try:
            exit_door_opened, status, _ = hikvision.open_door(
                terminal["ip"],
                terminal["port"],
                door_id=terminal.get("door_id", 1),
                username=terminal["username"],
                password=terminal["password"],
            )
            if not exit_door_opened:
                exit_open_error = f"HTTP {status}"
                print(
                    f"[CHIQISH ESHIGI XATO] {terminal['name']}: eshik ochilmadi ({exit_open_error})",
                    flush=True,
                )
        except Exception as exc:
            exit_open_error = type(exc).__name__
            print(
                f"[CHIQISH ESHIGI XATO] {terminal['name']}: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
            traceback.print_exc()

    stream_snapshot = snapshot_bytes is not None
    if is_exit_terminal and is_known:
        person_id = person["id"]
        if sub_type == 75 and exit_door_opened:
            state = "recorded"
            note = "Chiqish: eshik ochildi"
        else:
            state = "denied"
            if sub_type == 75:
                note = f"Chiqish: eshik ochilmadi ({exit_open_error or 'noma’lum xato'})"
            else:
                note = f"Chiqish: ruxsat etilmadi (sub={sub_type})"
    elif person and person["active"] == 1 and sub_type not in FACE_FAIL_MINORS:
        state = "recorded"
        person_id = person["id"]
        temp_note = f"Harorat: {temp}°C" if temp is not None else "Harorat: qayd etilmadi"
        note = f"{terminal['name']}: bazada bor, ruxsat etildi (sub={sub_type}); {temp_note}{extra_str}"
    elif person and person["active"] == 1:
        state = "denied"
        person_id = person["id"]
        note = f"{terminal['name']}: terminal kirishni rad etdi (sub={sub_type}){extra_str}"
    elif person:
        state = "denied"
        person_id = person["id"]
        note = f"{terminal['name']}: platformada faolsizlantirilgan shaxs (sub={sub_type}){extra_str}"
    else:
        person_id = None
        if direction == "exit":
            state = "review"
            note = "Chiqish: bazada yo'q shaxs — eshik ochilmadi"
        else:
            state = "review"
            label = f"emp={emp_no or '-'}"
            if name_hint:
                label += f", ism={name_hint}"
            temp_note = f"Harorat: {temp}°C" if temp is not None else "Harorat: qayd etilmadi"
            note = f"{terminal['name']}: bazada topilmadi ({label}, sub={sub_type}); {temp_note}{extra_str}"
    needs_snapshot = (state == "review" or direction == "exit") and not stream_snapshot

    try:
        minor_code = int(sub_type) if sub_type is not None else None
    except (TypeError, ValueError):
        minor_code = None
    eid = uid()
    snapshot_path = None
    if snapshot_bytes and (state == "review" or direction == "exit"):
        try:
            snapshot_path, _ = store_first_event_snapshot(eid, snapshot_bytes)
        except Exception as exc:
            print(f"[SNAPSHOT FAYL XATO] event_id={eid}: {type(exc).__name__}: {exc}")
    temperature = temp if isinstance(temp, (int, float)) else None
    with database() as d:
        d.write(
            """INSERT INTO events (id, person_id, direction, state, note, created_at, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (eid, person_id, direction, state, note, ts_us, sys_user_id),
        )
        d.write(
            """INSERT INTO event_meta
               (event_id, device_id, minor_code, snapshot, snapshot_path, temperature)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (eid, device_id, minor_code, snapshot_bytes, snapshot_path, temperature),
        )
    _remember_seen_serial(seen_key, now_mono)
    is_known = bool(person and person["active"] == 1)
    display_name = person["full_name"] if person else (name_hint or "Noma'lum")
    employee_id = (person["reference"] if person else emp_no) or None
    payload = {
        "holat": "kirish aniqlandi",
        "name": display_name,
        "id": employee_id,
        "harorat": temp,
        "vaqt": ev_time_str or None,
        "eshik_ochildi": exit_door_opened,
        "bazada_bormi": is_known,
    }
    if direction == "exit" and state != "review":
        _emit_access_log(payload)
    elif state == "recorded" and sub_type == 75:
        _queue_access_log(terminal, payload, allow_open=True, event_time=event_time)
    elif state == "review":
        _queue_access_log(terminal, payload, allow_open=False, event_time=event_time)
    else:
        _emit_access_log(payload)
    if needs_snapshot:
        worker = threading.Thread(
            target=_capture_snapshot_after_stream,
            args=(terminal, eid),
            daemon=True,
        )
        worker.start()
    return {"event_id": eid, "stream_snapshot": stream_snapshot}


def listen_terminal(terminal):
    url = f"http://{terminal['ip']}:{terminal['port']}/ISAPI/Event/notification/alertStream"
    auth = HTTPDigestAuth(terminal["username"], terminal["password"])
    try:
        terminal["frame_buffer"] = hikvision.get_rtsp_frame_buffer(
            terminal["ip"],
            terminal["username"],
            terminal["password"],
            port=terminal["port"],
        )
    except Exception:
        print(f"[RTSP BUFFER XATO] {terminal['name']}: kadr bufferini ishga tushirib bo'lmadi", flush=True)
        traceback.print_exc()
    try:
        with database() as d:
            terminal["device_id"] = _get_or_register_device_id(d, terminal)
    except Exception:
        print(f"[DEVICE ID XATO] {terminal['name']}: serialNo dedupe IP/port fallback ishlatiladi", flush=True)
        traceback.print_exc()

    while True:
        try:
            print(f"Ulanmoqda: {terminal['name']} ({terminal['ip']}:{terminal['port']}) ...")
            with requests.get(url, auth=auth, stream=True, timeout=(10, 65)) as resp:
                resp.raise_for_status()
                boundary = _parse_boundary(resp.headers.get("Content-Type", ""))
                multipart = MultipartParser(boundary) if boundary else None
                fallback = b""
                pending_snapshot = None
                latest_event_without_following_image = None
                print(f"Ulandi: {terminal['name']} (format={'multipart/' + boundary if boundary else 'JSON/XML stream'})")
                for chunk in resp.iter_content(chunk_size=4096):
                    if not chunk:
                        continue
                    if multipart:
                        parts = multipart.feed(chunk)
                        for headers, body in parts:
                            try:
                                event_data, image = parse_alert_part(headers, body)
                                if image:
                                    if latest_event_without_following_image and time.monotonic() - latest_event_without_following_image[1] <= _LOCK_OPEN_TTL:
                                        if latest_event_without_following_image[0] != "__discard__":
                                            worker = threading.Thread(
                                                target=_save_event_snapshot,
                                                args=(latest_event_without_following_image[0], image),
                                                daemon=True,
                                                name=f"event-image-{terminal['name']}",
                                            )
                                            worker.start()
                                        latest_event_without_following_image = None
                                    else:
                                        pending_snapshot = image
                                if event_data and "AccessControllerEvent" in event_data:
                                    _log_access_controller_event(terminal, event_data)
                                    state = str(event_data.get("eventState", "active")).lower()
                                    if state not in ("active", "1", "true"):
                                        ac = event_data.get("AccessControllerEvent") or {}
                                        try:
                                            event_sub_type = int(ac.get("subEventType", ac.get("minorEventType", event_data.get("subEventType", event_data.get("minorEventType")))))
                                        except (TypeError, ValueError):
                                            event_sub_type = None
                                        if event_sub_type != 22:
                                            print(f"[EVENT SKIP] {terminal['name']}: eventState={state}")
                                        continue
                                    latest_event_without_following_image = None
                                    saved = _dispatch_stream_event(terminal, event_data, pending_snapshot)
                                    pending_snapshot = None
                                    if saved:
                                        latest_event_without_following_image = (saved["event_id"], time.monotonic())
                                    elif _is_open_signal(event_data):
                                        latest_event_without_following_image = ("__discard__", time.monotonic())
                            except Exception:
                                print(f"[PARSE/DB XATO] {terminal['name']}", flush=True)
                                traceback.print_exc()
                    else:
                        fallback += chunk
                        payloads, fallback = _fallback_payloads(fallback)
                        for event_data in payloads:
                            if "AccessControllerEvent" not in event_data:
                                continue
                            try:
                                _log_access_controller_event(terminal, event_data)
                                _dispatch_stream_event(terminal, event_data, None)
                            except Exception:
                                print(f"[PARSE/DB XATO] {terminal['name']}", flush=True)
                                traceback.print_exc()

        except Exception:
            print(f"Aloqa uzildi ({terminal['name']}). 5 soniyadan keyin qayta ulaniladi...", flush=True)
            traceback.print_exc()
            time.sleep(5)


def sync_terminal_users(terminal, interval=15):
    """PostgreSQL master ma'lumotlarini terminalga sinxronlaydi."""
    while True:
        try:
            with database() as d:
                _get_system_user_id(d)
                device_id = terminal.get("device_id") or _get_or_register_device_id(d, terminal)
                if device_id:
                    terminal["device_id"] = device_id
            term_users = hikvision.fetch_all_users(
                terminal["ip"], terminal["port"],
                username=terminal["username"], password=terminal["password"],
            )
            term_map = {
                str(u.get("employeeNo", "")).strip(): u
                for u in term_users
                if isinstance(u, dict) and str(u.get("employeeNo", "")).strip()
            }
            with database() as d:
                db_rows = d.all(
                    "SELECT id, reference, full_name, active, photo, photo_path, updated_at "
                    "FROM people WHERE reference != '__unknown__' AND reference != ''"
                )
            db_refs = {str(row["reference"]).strip() for row in db_rows}
            for ref in term_map:
                if ref not in db_refs:
                    result = hikvision.delete_person(
                        terminal["ip"], terminal["port"], ref,
                        username=terminal["username"], password=terminal["password"],
                    )
                    if not result[0]:
                        print(f"[SYNC XATO] Platformada yo'q foydalanuvchini terminaldan o'chirib bo'lmadi ref={ref}: HTTP {result[1]} {result[2]}")
                    else:
                        print(f"[SYNC] Platformada yo'q foydalanuvchi terminaldan o'chirildi: {ref}")

            for row in db_rows:
                ref = str(row["reference"]).strip()
                remote = term_map.get(ref)
                if not row["active"]:
                    if remote:
                        result = hikvision.delete_person(
                            terminal["ip"], terminal["port"], ref,
                            username=terminal["username"], password=terminal["password"],
                        )
                        if not result[0]:
                            print(f"[SYNC XATO] Terminaldan faolsizlantirish bajarilmadi ref={ref}: HTTP {result[1]} {result[2]}")
                        else:
                            print(f"[SYNC] Terminaldan faolsizlantirildi: {ref}")
                    continue
                was_tracked = _person_sync_was_tracked(device_id, ref)
                if _person_sync_is_current(device_id, ref, row["updated_at"]):
                    continue
                terminal_name = str(row["full_name"])[:32]
                photo = read_profile_photo(row['photo_path'])
                if photo is None and row['photo'] is not None:
                    photo = bytes(row['photo'])
                has_unmatched_photo = bool(photo) and remote is not None and not remote.get("faceURL")
                if remote and str(remote.get("name") or "") == terminal_name and not has_unmatched_photo:
                    if not was_tracked:
                        _remember_synced_person(device_id, ref, row["updated_at"])
                        continue
                result = hikvision.sync_person(
                    terminal["ip"], terminal["port"], ref, row["full_name"],
                    photo if remote is None or has_unmatched_photo else None,
                    username=terminal["username"], password=terminal["password"],
                )
                if not result[0]:
                    print(f"[SYNC XATO] Platformadan terminalga yuborilmadi ref={ref}: {result[1]}")
                else:
                    _remember_synced_person(device_id, ref, row["updated_at"])
                    print(f"[SYNC] Platformadan terminalga yuborildi: {row['full_name']} (ref={ref})")

        except Exception as e:
            print(f"[SYNC XATO] {terminal['name']}: {type(e).__name__}: {e}")

        time.sleep(interval)


def main():
    init_db()
    terminals = _load_terminals()
    if not any(t["direction"] == "entry" for t in terminals):
        raise SystemExit("HIK_ENTRY_IP muhit o'zgaruvchisini kiriting!")
    for terminal in terminals:
        if not terminal["ip"] or not terminal["username"] or not terminal["password"]:
            raise SystemExit(
                f"{terminal['name']} uchun IP, username va password sozlamalarini kiriting!"
            )

    threads = []
    for t in terminals:
        th = threading.Thread(target=listen_terminal, args=(t,), daemon=True)
        th.start()
        threads.append(th)

        sync_th = threading.Thread(target=sync_terminal_users, args=(t, 15), daemon=True)
        sync_th.start()
        threads.append(sync_th)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("To'xtatildi.")


if __name__ == "__main__":
    main()
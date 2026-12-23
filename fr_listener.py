import datetime as dt
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests
from requests.auth import HTTPDigestAuth

from config import load_env, sqlite_path

load_env()
sqlite_path()

import hikvision
from db import database, init_db, uid

TZ = ZoneInfo("Asia/Tashkent")

# Terminallar ro'yxati (ikkinchi terminal ulanganda izohdan chiqarib qo'yasiz)
TERMINALS = [
    {
        "name": "Kirish terminali",
        "ip": os.environ.get("HIK_ENTRY_IP", "192.168.1.64"),
        "port": int(os.environ.get("HIK_ENTRY_PORT", "80")),
        "direction": "entry",
        "username": os.environ.get("HIK_USER", "admin"),
        "password": os.environ.get("HIK_PASSWORD", ""),
    },
    # {
    #     "name": "Chiqish terminali",
    #     "ip": os.environ.get("HIK_EXIT_IP", "192.168.1.65"),
    #     "port": int(os.environ.get("HIK_EXIT_PORT", "80")),
    #     "direction": "exit",
    # },
]

HIK_USER = os.environ.get("HIK_USER", "admin")
HIK_PASSWORD = os.environ.get("HIK_PASSWORD", "")

# Yuz tanilgan va tanilmagan asosiy subEventType/minorEventType kodlari (DS-K1TA70MI-T / DS-K1T341CMF)
FACE_OK_MINORS = {75}                                 # Yuz muvaffaqiyatli tanildi
FACE_FAIL_MINORS = {76, 102, 104, 25, 77, 153, 181}   # Yuz tanilmadi / ruxsat yo'q / niqob yoki harorat rad


def _get_system_ids(d):
    sys_user = d.one("SELECT id FROM users WHERE username=?", ("fr_system",))
    unk_person = d.one("SELECT id FROM people WHERE reference=?", ("__unknown__",))
    if not sys_user:
        raise RuntimeError("Avval 'python3 manage.py init-fr' buyrug'ini ishga tushiring!")
    if not unk_person:
        person_id = uid()
        now_ts = int(time.time())
        d.write(
            "INSERT INTO people (id,category,full_name,department,rank,position,reference,active,photo,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (person_id, "visitor", "Noma'lum", "", "", "", "__unknown__", 0, None, now_ts, now_ts),
        )
        unk_person = {"id": person_id}
    return sys_user["id"], unk_person["id"]


def _get_or_register_device_id(d, terminal):
    row = d.one(
        """SELECT v.id FROM devices v
           JOIN device_details m ON m.device_id = v.id
           WHERE m.ip = ? AND m.port = ?""",
        (terminal["ip"], terminal["port"]),
    )
    return row["id"] if row else None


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
    """Agar alertStream da rasm kelmasa, terminal kamerasidan to'g'ridan-to'g'ri kadr oladi."""
    auth = HTTPDigestAuth(HIK_USER, HIK_PASSWORD)
    for ch in ("101", "1"):
        url = f"http://{terminal['ip']}:{terminal['port']}/ISAPI/Streaming/channels/{ch}/picture"
        try:
            r = requests.get(url, auth=auth, timeout=5)
            if r.status_code == 200 and r.content.startswith(b"\xff\xd8"):
                return r.content
            print(f"[SNAPSHOT] {terminal['name']}: {url.rsplit('/', 1)[-1]} HTTP {r.status_code}")
        except requests.RequestException as e:
            print(f"[SNAPSHOT XATO] {terminal['name']}: {type(e).__name__}: {e}")
    return None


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
_PENDING_ACCESS_LOGS = {}
_PENDING_ACCESS_LOCK = threading.Lock()
_LOCK_OPEN_TTL = 10.0


def _event_datetime(value):
    parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def _emit_access_log(payload):
    print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)


def _remove_pending_log(entry):
    entries = _PENDING_ACCESS_LOGS.get(entry["ip"], [])
    if entry in entries:
        entries.remove(entry)
    if not entries:
        _PENDING_ACCESS_LOGS.pop(entry["ip"], None)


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
        "ip": terminal["ip"],
        "created": time.monotonic(),
        "event_time": event_time,
        "payload": payload,
        "allow_open": allow_open,
        "emitted": False,
        "timer": None,
    }
    with _PENDING_ACCESS_LOCK:
        _PENDING_ACCESS_LOGS.setdefault(entry["ip"], []).append(entry)
        timer = threading.Timer(_LOCK_OPEN_TTL, _expire_pending_log, args=(entry,))
        timer.daemon = True
        entry["timer"] = timer
        timer.start()
    return entry


def _confirm_pending_access(terminal, event_time):
    now_mono = time.monotonic()
    payload = None
    with _PENDING_ACCESS_LOCK:
        entries = _PENDING_ACCESS_LOGS.get(terminal["ip"], [])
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


def _temperature_value(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def _save_event_snapshot(event_id, snapshot_bytes):
    try:
        with database() as d:
            updated = d.write(
                "UPDATE event_meta SET snapshot=? WHERE event_id=? AND snapshot IS NULL",
                (snapshot_bytes, event_id),
            )
            if not updated and not d.one("SELECT event_id FROM event_meta WHERE event_id=?", (event_id,)):
                raise RuntimeError("event_meta row not found")
    except Exception as e:
        print(f"[SNAPSHOT DB XATO] event_id={event_id}: {type(e).__name__}: {e}")


def _capture_snapshot_after_stream(terminal, event_id):
    deadline = time.monotonic() + 1.0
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


def handle_event(terminal, event_data, snapshot_bytes=None):
    ac = event_data.get("AccessControllerEvent") or {}
    if not isinstance(ac, dict):
        raise ValueError('AccessControllerEvent payload is not an object')
    sub_type = ac.get("subEventType")
    if sub_type is None:
        sub_type = ac.get("minorEventType")
    if sub_type is None:
        sub_type = event_data.get("subEventType", event_data.get("minorEventType"))
    try:
        sub_type = int(sub_type) if sub_type is not None else None
    except (TypeError, ValueError):
        pass
    if sub_type == 22:
        return None

    serial_no = ac.get("serialNo")
    seen_key = (terminal["ip"], str(serial_no)) if serial_no is not None else None
    now_mono = time.monotonic()
    for old_key, seen_at in list(_SEEN_SERIALS.items()):
        if now_mono - seen_at > _SEEN_TTL:
            del _SEEN_SERIALS[old_key]
    if sub_type not in (21, 22) and seen_key is not None and seen_key in _SEEN_SERIALS:
        print(f"[DUPLIKAT] {terminal['name']}: serialNo={serial_no}")
        return

    ev_time_str = event_data.get("dateTime") or ""
    event_time = dt.datetime.now(TZ)
    if ev_time_str:
        try:
            event_time = _event_datetime(ev_time_str)
            age = (dt.datetime.now(TZ) - event_time).total_seconds()
            if abs(age) > 60:
                print(f"[ESKI] O'tkazildi: {ev_time_str} (farq={int(age)}s) | {ac.get('name','')}")
                return
        except (TypeError, ValueError):
            print(f"[VAQT XATO] {terminal['name']}: dateTime={ev_time_str!r}; joriy vaqt qo'llanadi")

    if sub_type == 21:
        _confirm_pending_access(terminal, event_time)
        return
    event_state = str(event_data.get("eventState", ac.get("eventState", "active"))).lower()
    if event_state not in ("active", "1", "true"):
        print(f"[EVENT SKIP] {terminal['name']}: eventState={event_state}")
        return

    major = ac.get("majorEventType")
    if major is None:
        major = event_data.get("majorEventType")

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

    # Faqat kirish-chiqish (major=5) hodisalarini olamiz
    try:
        if major is not None and int(major) != 5:
            return
    except (TypeError, ValueError):
        print(f"[EVENT XATO] {terminal['name']}: noto'g'ri majorEventType={major!r}")
        return

    if not emp_no and sub_type not in FACE_OK_MINORS and sub_type not in FACE_FAIL_MINORS:
        return

    ts_us = int(event_time.timestamp() * 1_000_000)
    direction = terminal["direction"]
    attendance = str(ac.get("attendanceStatus") or "").replace('_', '').lower()
    if attendance in ("checkout", "breakout", "leave", "out"):
        direction = "exit"
    elif attendance in ("checkin", "breakin", "arrive", "in"):
        direction = "entry"

    with database() as d:
        sys_user_id, unknown_id = _get_system_ids(d)
        device_id = _get_or_register_device_id(d, terminal)

        person = None
        if emp_no:
            person = d.one(
                "SELECT id, full_name, reference, active FROM people WHERE reference=? ORDER BY active DESC LIMIT 1",
                (emp_no,),
            )

        stream_snapshot = snapshot_bytes is not None
        if person and person["active"] == 1:
            state = "recorded"
            temp_note = f"Harorat: {temp}°C" if temp is not None else "Harorat: qayd etilmadi"
            note = f"{terminal['name']}: bazada bor, ruxsat etildi (sub={sub_type}); {temp_note}{extra_str}"
            person_id = person["id"]
            # Eslatma: eshikni terminalning o'zi ochadi, Python open_door() chaqirmaydi!
        elif person:
            state = "denied"
            person_id = person["id"]
            note = f"{terminal['name']}: platformada faolsizlantirilgan shaxs (sub={sub_type}){extra_str}"
        else:
            state = "review"
            person_id = unknown_id
            label = f"emp={emp_no or '-'}"
            if name_hint:
                label += f", ism={name_hint}"
            temp_note = f"Harorat: {temp}°C" if temp is not None else "Harorat: qayd etilmadi"
            note = f"{terminal['name']}: bazada topilmadi ({label}, sub={sub_type}); {temp_note}{extra_str}"
        needs_snapshot = state == "review" and not stream_snapshot

        try:
            minor_code = int(sub_type) if sub_type is not None else None
        except (TypeError, ValueError):
            minor_code = None
        eid = uid()
        d.write(
            """INSERT INTO events (id, person_id, direction, state, note, created_at, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (eid, person_id, direction, state, note, ts_us, sys_user_id),
        )
        d.write(
            """INSERT INTO event_meta (event_id, device_id, minor_code, snapshot)
               VALUES (?, ?, ?, ?)""",
            (eid, device_id, minor_code, snapshot_bytes),
        )
    if sub_type not in (21, 22) and seen_key is not None:
        _SEEN_SERIALS[seen_key] = now_mono
        if len(_SEEN_SERIALS) > 5000:
            oldest = sorted(_SEEN_SERIALS.items(), key=lambda item: item[1])[:1000]
            for old_key, _ in oldest:
                del _SEEN_SERIALS[old_key]
    is_known = bool(person and person["active"] == 1)
    display_name = person["full_name"] if person else (name_hint or "Noma'lum")
    employee_id = (person["reference"] if person else emp_no) or None
    payload = {
        "holat": "kirish aniqlandi",
        "name": display_name,
        "id": employee_id,
        "harorat": temp,
        "vaqt": ev_time_str or None,
        "eshik_ochildi": False,
        "bazada_bormi": is_known,
    }
    if state == "recorded" and sub_type == 75:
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
                                        _save_event_snapshot(latest_event_without_following_image[0], image)
                                        latest_event_without_following_image = None
                                    else:
                                        pending_snapshot = image
                                if event_data and "AccessControllerEvent" in event_data:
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
                                    saved = handle_event(terminal, event_data, pending_snapshot)
                                    pending_snapshot = None
                                    if saved:
                                        latest_event_without_following_image = (saved["event_id"], time.monotonic())
                            except Exception as e:
                                print(f"[PARSE/DB XATO] {terminal['name']}: {type(e).__name__}: {e}")
                    else:
                        fallback += chunk
                        payloads, fallback = _fallback_payloads(fallback)
                        for event_data in payloads:
                            if "AccessControllerEvent" not in event_data:
                                continue
                            try:
                                handle_event(terminal, event_data, None)
                            except Exception as e:
                                print(f"[PARSE/DB XATO] {terminal['name']}: {type(e).__name__}: {e}")

        except Exception as e:
            print(f"Aloqa uzildi ({terminal['name']}): {e}. 5 soniyadan keyin qayta ulaniladi...")
            time.sleep(5)


def sync_terminal_users(terminal, interval=15):
    """Terminal <-> Platforma ikki tomonlama sinxronizatsiya oqimi."""
    while True:
        try:
            term_users = hikvision.fetch_all_users(
                terminal["ip"], terminal["port"],
                username=terminal["username"], password=terminal["password"],
            )
            term_map = {
                str(u.get("employeeNo", "")).strip(): u
                for u in term_users
                if isinstance(u, dict) and str(u.get("employeeNo", "")).strip()
            }
            now_ts = int(time.time())
            with database() as d:
                _get_system_ids(d)
                existing = d.all("SELECT reference FROM people WHERE reference != '__unknown__' AND reference != ''")
                known_refs = {str(row["reference"]).strip() for row in existing}

            for ref, terminal_user in term_map.items():
                if ref in known_refs or ref == "__unknown__":
                    continue
                name = str(terminal_user.get("name") or ref).strip() or ref
                photo = None
                face_url = terminal_user.get("faceURL") or ""
                if face_url:
                    try:
                        photo = hikvision.fetch_user_face(
                            terminal["ip"], terminal["port"], face_url,
                            username=terminal["username"], password=terminal["password"],
                        )
                    except Exception as e:
                        print(f"[SYNC XATO] Terminal rasmi olinmadi ref={ref}: {type(e).__name__}: {e}")
                with database() as d:
                    already = d.one("SELECT id FROM people WHERE reference=? LIMIT 1", (ref,))
                    if not already:
                        pid = uid()
                        d.write(
                            "INSERT INTO people (id, category, full_name, department, rank, position, reference, active, photo, created_at, updated_at) "
                            "VALUES (?, 'civilian', ?, '', '', '', ?, 1, ?, ?, ?)",
                            (pid, name, ref, photo, now_ts, now_ts),
                        )
                        print(f"[SYNC] Terminaldan platformaga qo'shildi: {name} (ref={ref})")

            with database() as d:
                db_rows = d.all(
                    "SELECT id, reference, full_name, active, photo "
                    "FROM people WHERE reference != '__unknown__' AND reference != ''"
                )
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
                terminal_name = str(row["full_name"])[:32]
                has_unmatched_photo = bool(row["photo"]) and remote is not None and not remote.get("faceURL")
                if remote and str(remote.get("name") or "") == terminal_name and not has_unmatched_photo:
                    continue
                result = hikvision.sync_person(
                    terminal["ip"], terminal["port"], ref, row["full_name"],
                    row["photo"] if remote is None or has_unmatched_photo else None,
                    username=terminal["username"], password=terminal["password"],
                )
                if not result[0]:
                    print(f"[SYNC XATO] Platformadan terminalga yuborilmadi ref={ref}: {result[1]}")
                else:
                    print(f"[SYNC] Platformadan terminalga yuborildi: {row['full_name']} (ref={ref})")

        except Exception as e:
            print(f"[SYNC XATO] {terminal['name']}: {type(e).__name__}: {e}")

        time.sleep(interval)


def main():
    init_db()
    if not HIK_PASSWORD:
        raise SystemExit("HIK_PASSWORD muhit o'zgaruvchisini kiriting!")
    if not TERMINALS[0]["ip"]:
        raise SystemExit("HIK_ENTRY_IP muhit o'zgaruvchisini kiriting!")

    threads = []
    for t in TERMINALS:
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
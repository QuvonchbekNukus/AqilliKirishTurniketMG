import datetime as dt
import json
import os
import threading
import time
from zoneinfo import ZoneInfo

import requests
from requests.auth import HTTPDigestAuth

import hikvision
from db import database, uid

TZ = ZoneInfo("Asia/Tashkent")

# Terminallar ro'yxati (ikkinchi terminal ulanganda izohdan chiqarib qo'yasiz)
TERMINALS = [
    {
        "name": "Kirish terminali",
        "ip": os.environ.get("HIK_ENTRY_IP", "192.168.1.64"),
        "port": int(os.environ.get("HIK_ENTRY_PORT", "80")),
        "direction": "entry",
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

# Yuz tanilgan va tanilmagan asosiy subEventType/minorEventType kodlari (DS-K1T341CMF)
FACE_OK_MINORS = {75}                             # Yuz muvaffaqiyatli tanildi
FACE_FAIL_MINORS = {76, 102, 104, 25, 77, 153}    # Yuz tanilmadi / ruxsat yo'q


def _get_system_ids(d):
    sys_user = d.one("SELECT id FROM users WHERE username=?", ("fr_system",))
    unk_person = d.one("SELECT id FROM people WHERE reference=?", ("__unknown__",))
    if not sys_user or not unk_person:
        raise RuntimeError("Avval 'python3 manage.py init-fr' buyrug'ini ishga tushiring!")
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
        except Exception:
            pass
    return None


def handle_event(terminal, event_data, snapshot_bytes=None):
    ac = event_data.get("AccessControllerEvent") or {}
    sub_type = ac.get("subEventType")
    if sub_type is None:
        sub_type = ac.get("minorEventType")
    major = ac.get("majorEventType")
    if major is None:
        major = event_data.get("majorEventType")

    emp_no = str(ac.get("employeeNoString") or "").strip()
    name_hint = str(ac.get("name") or "").strip()

    # Faqat kirish-chiqish (major=5) hodisalarini olamiz
    if major is not None and int(major) != 5:
        return

    # Diagnostika: terminaldan kelgan har bir kirish-chiqish hodisasini ko'rish
    print(f"[RAW] {terminal['name']} | major={major} sub={sub_type} emp={emp_no!r} name={name_hint!r}")

    if not emp_no and sub_type not in FACE_OK_MINORS and sub_type not in FACE_FAIL_MINORS:
        return

    ts_us = time.time_ns() // 1000
    direction = terminal["direction"]

    with database() as d:
        sys_user_id, unknown_id = _get_system_ids(d)
        device_id = _get_or_register_device_id(d, terminal)

        person = None
        if emp_no:
            person = d.one(
                "SELECT id, full_name, active FROM people WHERE reference=?",
                (emp_no,),
            )

        if person and person["active"] == 1:
            state = "recorded"
            note = f"{terminal['name']}: bazada bor, avtomatik ruxsat berildi (sub={sub_type})"
            person_id = person["id"]
            # Eshikni admindan so'ramasdan avtomatik ochish
            try:
                hikvision.open_door(terminal["ip"], terminal["port"], door_id=1)
            except Exception as e:
                print(f"Eshikni ochishda xato ({terminal['name']}): {e}")
        else:
            state = "review"
            person_id = unknown_id
            label = f"emp={emp_no or '-'}"
            if name_hint:
                label += f", ism={name_hint}"
            note = f"{terminal['name']}: bazada topilmadi ({label}, sub={sub_type})"

        # Bazada yo'q odam bo'lsa, rasmni kafolatlab olamiz
        if not snapshot_bytes and state == "review":
            snapshot_bytes = _capture_camera_snapshot(terminal)

        eid = uid()
        d.write(
            """INSERT INTO events (id, person_id, direction, state, note, created_at, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (eid, person_id, direction, state, note, ts_us, sys_user_id),
        )
        d.write(
            """INSERT INTO event_meta (event_id, device_id, minor_code, snapshot)
               VALUES (?, ?, ?, ?)""",
            (eid, device_id, int(sub_type) if sub_type is not None else None, snapshot_bytes),
        )
        print(
            f"[{dt.datetime.now(TZ).strftime('%H:%M:%S')}] {terminal['name']} "
            f"({direction}) | {state} | rasm={'bor' if snapshot_bytes else 'yoq'} | {note}"
        )



def listen_terminal(terminal):
    url = f"http://{terminal['ip']}:{terminal['port']}/ISAPI/Event/notification/alertStream"
    auth = HTTPDigestAuth(HIK_USER, HIK_PASSWORD)

    while True:
        try:
            print(f"Ulanmoqda: {terminal['name']} ({terminal['ip']}:{terminal['port']}) ...")
            with requests.get(url, auth=auth, stream=True, timeout=(10, 65)) as resp:
                resp.raise_for_status()
                print(f"Ulandi: {terminal['name']}")

                buf = b""
                pending_event = None
                last_event_time = 0.0

                for chunk in resp.iter_content(chunk_size=4096):
                    if not chunk:
                        continue
                    buf += chunk

                    # Boundary orqali bo'laklarga ajratmasdan, JSON va JPEG larni alohida topamiz
                    while True:
                        j_start = buf.find(b'{"ipAddress"')
                        if j_start == -1:
                            j_start = buf.find(b'{\r\n\t"ipAddress"')
                        if j_start == -1:
                            j_start = buf.find(b'{\n\t"ipAddress"')
                        if j_start == -1:
                            j_start = buf.find(b"AccessControllerEvent")
                            if j_start != -1:
                                j_start = buf.rfind(b"{", 0, j_start)
                        if j_start == -1:
                            break

                        # JSON oxirini raw_decode bilan topamiz
                        text = buf[j_start:].decode("utf-8", errors="ignore")
                        try:
                            event_data, end_idx = json.JSONDecoder().raw_decode(text)
                        except json.JSONDecodeError:
                            # JSON hali to'liq kelmagan — keyingi chunk ni kutamiz
                            break

                        # Shu JSON ga tegishli qismni buferdan kesib tashlaymiz
                        raw_end = j_start + len(text[:end_idx].encode("utf-8", errors="ignore"))
                        snap = _extract_jpeg(buf[:raw_end]) or _extract_jpeg(buf[raw_end:])
                        buf = buf[raw_end:]

                        if "AccessControllerEvent" in event_data:
                            try:
                                handle_event(terminal, event_data, snap)
                            except Exception as e:
                                print(f"Baza xatosi ({terminal['name']}): {e}")

                    # Bufer haddan tashqari kattalashib ketmasligi uchun
                    if len(buf) > 1024 * 1024:
                        buf = buf[-256 * 1024 :]

        except Exception as e:
            print(f"Aloqa uzildi ({terminal['name']}): {e}. 5 soniyadan keyin qayta ulaniladi...")
            time.sleep(5)




def sync_terminal_users(terminal, interval=15):
    """Terminal <-> Platforma ikki tomonlama sinxronizatsiya oqimi."""
    while True:
        try:
            term_users = hikvision.fetch_all_users(terminal["ip"], terminal["port"])
            term_map = {
                str(u.get("employeeNo", "")).strip(): u
                for u in term_users
                if str(u.get("employeeNo", "")).strip()
            }

            now_ts = int(time.time())
            with database() as d:
                db_rows = d.all(
                    "SELECT id, reference, full_name, active, "
                    "CASE WHEN photo IS NULL THEN 0 ELSE 1 END AS has_photo "
                    "FROM people WHERE reference != '__unknown__' AND reference != ''"
                )
                db_map = {str(r["reference"]).strip(): r for r in db_rows}

                # 1. Terminalda bor -> platformada qo'shish yoki yangilash
                for ref, u in term_map.items():
                    name = str(u.get("name") or ref).strip()
                    face_url = u.get("faceURL") or ""
                    if ref not in db_map:
                        photo = hikvision.fetch_user_face(terminal["ip"], terminal["port"], face_url) if face_url else None
                        pid = uid()
                        d.write(
                            "INSERT INTO people (id, category, full_name, department, rank, position, reference, active, photo, created_at, updated_at) "
                            "VALUES (?, ?, ?, '', '', '', ?, 1, ?, ?, ?)",
                            (pid, "civilian", name, ref, photo, now_ts, now_ts),
                        )
                        print(f"[SYNC] Terminaldan qo'shildi: {name} (ref={ref})")
                    else:
                        row = db_map[ref]
                        if row["full_name"] != name or row["active"] == 0:
                            d.write(
                                "UPDATE people SET full_name=?, active=1, updated_at=? WHERE id=?",
                                (name, now_ts, row["id"]),
                            )
                            print(f"[SYNC] Terminaldan yangilandi: {name} (ref={ref})")
                        if not row["has_photo"] and face_url:
                            photo = hikvision.fetch_user_face(terminal["ip"], terminal["port"], face_url)
                            if photo:
                                d.write("UPDATE people SET photo=?, updated_at=? WHERE id=?", (photo, now_ts, row["id"]))

                # 2. Platformada bor (active=1), lekin terminalda o'chirilgan -> platformada nofaol qilish
                for ref, row in db_map.items():
                    if row["active"] == 1 and ref not in term_map:
                        d.write("UPDATE people SET active=0, updated_at=? WHERE id=?", (now_ts, row["id"]))
                        print(f"[SYNC] Terminalda o'chirilgan, platformada nofaol qilindi: {row['full_name']} (ref={ref})")

        except Exception as e:
            print(f"[SYNC XATO] {terminal['name']}: {e}")

        time.sleep(interval)


def main():
    if not HIK_PASSWORD:
        raise SystemExit("HIK_PASSWORD muhit o'zgaruvchisini kiriting!")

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
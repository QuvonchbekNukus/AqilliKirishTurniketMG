import json
import os
import requests
from requests.auth import HTTPDigestAuth


def _credentials():
    """Parol va loginni muhit o'zgaruvchisidan oladi."""
    user = os.environ.get("HIK_USER", "admin")
    password = os.environ.get("HIK_PASSWORD", "")
    return user, password


def open_door(ip, port=80, door_id=1, username=None, password=None, timeout=5):
    """Turniket/eshikni masofadan ochish (PUT XML)."""
    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p

    url = f"http://{ip}:{port}/ISAPI/AccessControl/RemoteControl/door/{door_id}"
    xml_data = """<RemoteControlDoor>
    <cmd>open</cmd>
</RemoteControlDoor>"""

    resp = requests.put(
        url,
        data=xml_data,
        auth=HTTPDigestAuth(username, password),
        headers={"Content-Type": "application/xml"},
        timeout=timeout,
    )
    return resp.status_code == 200, resp.status_code, resp.text


def sync_user_info(ip, port, emp_no, full_name, begin_time="2026-01-01T00:00:00", end_time="2030-12-31T23:59:59", username=None, password=None, timeout=8):
    """Foydalanuvchini terminalga qo'shish yoki yangilash."""
    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p

    url = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Record?format=json"
    payload = {
        "UserInfo": {
            "employeeNo": str(emp_no),
            "name": full_name[:32],  # Hikvision limitiga moslab
            "userType": "normal",
            "Valid": {
                "enable": True,
                "beginTime": begin_time,
                "endTime": end_time,
            },
            "doorRight": "1",
            "RightPlan": [{"doorNo": 1, "planTemplateNo": "1"}],
        }
    }
    resp = requests.post(
        url,
        json=payload,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    if resp.status_code == 200:
        return True, resp.status_code, resp.text

    # Agar user allaqachon mavjud bo'lsa, Modify orqali yangilaymiz
    url_mod = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Modify?format=json"
    resp = requests.put(
        url_mod,
        json=payload,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    return resp.status_code == 200, resp.status_code, resp.text


def sync_face_photo(ip, port, emp_no, photo_bytes, username=None, password=None, timeout=12):
    """Odamning JPEG rasmini terminalga yuklash (FDLib FaceDataRecord)."""
    if not photo_bytes:
        return False, 0, "No photo bytes"

    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p

    url = f"http://{ip}:{port}/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json"
    face_record = {
        "faceLibType": "blackFD",
        "FDID": "1",
        "FPID": str(emp_no),
    }
    files = {
        "FaceDataRecord": (None, json.dumps(face_record), "application/json"),
        "FaceImage": ("face.jpg", photo_bytes, "image/jpeg"),
    }
    resp = requests.post(
        url,
        files=files,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    return resp.status_code == 200, resp.status_code, resp.text


def sync_person(ip, port, emp_no, full_name, photo_bytes=None, username=None, password=None):
    """Foydalanuvchi + (agar bo'lsa) yuz rasmini bitta chaqiruvda yuklash."""
    ok, code, text = sync_user_info(ip, port, emp_no, full_name, username=username, password=password)
    if not ok:
        return False, f"UserInfo error ({code}): {text}"

    if photo_bytes:
        f_ok, f_code, f_text = sync_face_photo(ip, port, emp_no, photo_bytes, username=username, password=password)
        if not f_ok:
            return False, f"FacePhoto error ({f_code}): {f_text}"

    return True, "OK"


def delete_person(ip, port, emp_no, username=None, password=None, timeout=8):
    """Odamni terminal xotirasidan o'chirish."""
    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p

    url = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Delete?format=json"
    payload = {
        "UserInfoDelCond": {
            "EmployeeNoList": [{"employeeNo": str(emp_no)}]
        }
    }
    resp = requests.put(
        url,
        json=payload,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    return resp.status_code == 200, resp.status_code, resp.text

def fetch_all_users(ip, port=80, timeout=10):
    """Terminaldan barcha foydalanuvchilar ro'yxatini olib keladi."""
    url = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Search?format=json"
    auth = HTTPDigestAuth(
        os.environ.get("HIK_USER", "admin"),
        os.environ.get("HIK_PASSWORD", ""),
    )
    users = []
    pos = 0
    batch = 30
    while True:
        payload = {
            "UserInfoSearchCond": {
                "searchID": "1",
                "searchResultPosition": pos,
                "maxResults": batch,
            }
        }
        resp = requests.post(url, json=payload, auth=auth, timeout=timeout)
        resp.raise_for_status()
        data = resp.json().get("UserInfoSearch") or {}
        items = data.get("UserInfo") or []
        users.extend(items)
        total = int(data.get("totalMatches") or 0)
        pos += len(items)
        if not items or pos >= total:
            break
    return users


def fetch_user_face(ip, port, face_url, timeout=10):
    """Terminalda saqlangan yuz rasmini (JPEG bytes) yuklab oladi."""
    if not face_url:
        return None
    full_url = face_url if face_url.startswith("http") else f"http://{ip}:{port}{face_url}"
    auth = HTTPDigestAuth(
        os.environ.get("HIK_USER", "admin"),
        os.environ.get("HIK_PASSWORD", ""),
    )
    try:
        resp = requests.get(full_url, auth=auth, timeout=timeout)
        if resp.status_code == 200 and resp.content.startswith(b"\xff\xd8"):
            return resp.content
    except Exception:
        pass
    return None
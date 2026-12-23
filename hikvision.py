import json
import os
import xml.etree.ElementTree as ET
from urllib.parse import urlparse
import requests
from requests.auth import HTTPDigestAuth

from config import load_env

load_env()


def _credentials():
    """Parol va loginni muhit o'zgaruvchisidan oladi."""
    user = os.environ.get("HIK_USER", "admin")
    password = os.environ.get("HIK_PASSWORD", "")
    return user, password


def _response_ok(resp):
    if resp.status_code != 200:
        return False
    text = resp.text.strip()
    if not text:
        return True
    try:
        payload = json.loads(text)
    except ValueError:
        try:
            root = ET.fromstring(text)
            payload = {child.tag.rsplit('}', 1)[-1]: (child.text or '').strip() for child in root}
        except ET.ParseError:
            return False
    status = payload.get("statusCode")
    sub_status = str(payload.get("subStatusCode", "ok")).lower()
    return str(status) in ("1", "None") and sub_status in ("ok", "success")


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
    return _response_ok(resp), resp.status_code, resp.text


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
    if _response_ok(resp):
        return True, resp.status_code, resp.text

    # Agar user allaqachon mavjud bo'lsa, Modify orqali yangilaymiz
    url_mod = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Modify?format=json"
    resp = requests.put(
        url_mod,
        json=payload,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    return _response_ok(resp), resp.status_code, resp.text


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
    return _response_ok(resp), resp.status_code, resp.text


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
    return _response_ok(resp), resp.status_code, resp.text

def fetch_all_users(ip, port=80, timeout=10, username=None, password=None):
    """Terminaldan barcha foydalanuvchilar ro'yxatini olib keladi."""
    url = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Search?format=json"
    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p
    auth = HTTPDigestAuth(username, password)
    users = []
    pos = 0
    batch = 30
    search_id = "mgsa-user-sync"
    while True:
        payload = {
            "UserInfoSearchCond": {
                "searchID": search_id,
                "searchResultPosition": pos,
                "maxResults": batch,
            }
        }
        resp = requests.post(url, json=payload, auth=auth, timeout=timeout)
        resp.raise_for_status()
        response_data = resp.json()
        if not _response_ok(resp):
            raise RuntimeError(f"Hikvision user search failed: HTTP {resp.status_code}, {response_data}")
        data = response_data.get("UserInfoSearch")
        if not isinstance(data, dict):
            raise RuntimeError("Hikvision user search response is missing UserInfoSearch")
        items = data.get("UserInfo") or []
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            raise RuntimeError("Hikvision UserInfoSearch.UserInfo is not a list")
        users.extend(items)
        total = int(data.get("totalMatches") or data.get("numOfMatches") or 0)
        pos += len(items)
        if not items or (total and pos >= total) or len(items) < batch:
            break
        if pos > 100000:
            raise RuntimeError("Hikvision user search exceeded safety limit")
    return users


def fetch_user_face(ip, port, face_url, timeout=10, username=None, password=None):
    """Terminalda saqlangan yuz rasmini (JPEG bytes) yuklab oladi."""
    if not face_url:
        return None
    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p
    base = f"http://{ip}:{port}"
    parsed = urlparse(face_url)
    if parsed.scheme and (parsed.scheme != "http" or parsed.hostname != ip or parsed.port not in (None, int(port))):
        raise ValueError("Hikvision face URL points outside the configured terminal")
    full_url = face_url if parsed.scheme else base + (face_url if face_url.startswith("/") else "/" + face_url)
    resp = requests.get(full_url, auth=HTTPDigestAuth(username, password), timeout=timeout)
    resp.raise_for_status()
    if not resp.content.startswith(b"\xff\xd8"):
        raise ValueError(f"Hikvision face response is not JPEG (HTTP {resp.status_code})")
    return resp.content
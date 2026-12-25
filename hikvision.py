import json
import logging
import os
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlparse
import requests
from requests.auth import HTTPDigestAuth

from config import load_env

load_env()
LOG = logging.getLogger(__name__)
_RTSP_LOCK = threading.Lock()
_RTSP_OPTIONS_LOCK = threading.Lock()
_FRAME_BUFFERS = {}
_FRAME_BUFFERS_LOCK = threading.Lock()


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


class RTSPFrameBuffer:
    def __init__(self, ip, user, password, port=80, channel="102"):
        self.ip = str(ip)
        self.user = user
        self.password = password
        self.port = int(port)
        self.channel = str(channel)
        self._frame = None
        self._frame_at = 0.0
        self._frame_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._capture_loop,
            daemon=True,
            name=f"rtsp-frame-buffer-{self.ip}",
        )
        self._thread.start()

    def _capture_loop(self):
        try:
            import cv2
        except ImportError:
            print(
                "[RTSP BUFFER XATO] OpenCV o'rnatilmagan. "
                "O'rnatish: python -m pip install opencv-python-headless",
                flush=True,
            )
            return

        encoded_user = quote(self.user, safe="")
        encoded_password = quote(self.password, safe="")
        channels = [self.channel]
        if self.channel == "102":
            channels.append("101")
        timeout_params = []
        if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
            timeout_params.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 2000))
        if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
            timeout_params.extend((cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000))

        reported_failure = False
        while not self._stop.is_set():
            capture = None
            display_url = (
                f"rtsp://<redacted>@{self.ip}:554/"
                f"Streaming/Channels/{channels[0]}"
            )
            open_error = None
            try:
                for channel in channels:
                    url = (
                        f"rtsp://{encoded_user}:{encoded_password}@{self.ip}:554/"
                        f"Streaming/Channels/{channel}"
                    )
                    candidate = cv2.VideoCapture()
                    opened = False
                    try:
                        with _RTSP_OPTIONS_LOCK:
                            previous_options = os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS")
                            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
                            try:
                                if timeout_params:
                                    opened = candidate.open(url, cv2.CAP_FFMPEG, timeout_params)
                                else:
                                    opened = candidate.open(url, cv2.CAP_FFMPEG)
                            finally:
                                if previous_options is None:
                                    os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)
                                else:
                                    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = previous_options
                    except Exception as exc:
                        open_error = type(exc).__name__
                    if opened:
                        capture = candidate
                        display_url = (
                            f"rtsp://<redacted>@{self.ip}:554/"
                            f"Streaming/Channels/{channel}"
                        )
                        break
                    try:
                        candidate.release()
                    except Exception:
                        LOG.exception("[RTSP BUFFER XATO] Capture release bajarilmadi")

                if capture is None:
                    if not reported_failure:
                        detail = f"; {open_error}" if open_error else ""
                        print(
                            f"[RTSP BUFFER XATO] 102/101 oqimlari ochilmadi"
                            f"{detail}; URL={display_url}",
                            flush=True,
                        )
                    reported_failure = True
                else:
                    print(
                        f"[RTSP BUFFER] "
                        f"{'Oqim qayta ulandi' if reported_failure else 'Oqim ulandi'}; "
                        f"URL={display_url}",
                        flush=True,
                    )
                    reported_failure = False
                    while not self._stop.is_set():
                        read_ok, frame = capture.read()
                        if not read_ok or frame is None:
                            if not reported_failure:
                                print(
                                    f"[RTSP BUFFER XATO] Oqimdan kadr olinmadi; "
                                    f"URL={display_url}",
                                    flush=True,
                                )
                            reported_failure = True
                            break
                        with self._frame_lock:
                            self._frame = frame
                            self._frame_at = time.monotonic()
            except Exception as exc:
                if not reported_failure:
                    print(
                        f"[RTSP BUFFER XATO] {type(exc).__name__}; URL={display_url}",
                        flush=True,
                    )
                reported_failure = True
            finally:
                if capture is not None:
                    try:
                        capture.release()
                    except Exception:
                        LOG.exception("[RTSP BUFFER XATO] Capture release bajarilmadi")
            if not self._stop.is_set():
                self._stop.wait(2.0)

    def get_latest_jpeg(self, max_age=5.0):
        with self._frame_lock:
            frame = self._frame
            frame_at = self._frame_at
        if frame is not None and time.monotonic() - frame_at <= max_age:
            try:
                import cv2
                encoded_ok, encoded = cv2.imencode(".jpg", frame)
                if encoded_ok:
                    image = encoded.tobytes()
                    if image.startswith(b"\xff\xd8") and len(image) <= 5 * 1024 * 1024:
                        return image
            except Exception:
                LOG.exception("[RTSP BUFFER XATO] Kadrni JPEG ga aylantirib bo'lmadi")

        print(
            f"[RTSP BUFFER] Yangi kadr mavjud emas; snapshot fallback ishlatiladi ({self.ip})",
            flush=True,
        )
        return capture_snapshot(
            self.ip, self.port, self.user, self.password, channel=int(self.channel)
        )


def get_rtsp_frame_buffer(ip, user, password, port=80, channel="102"):
    key = (str(ip), int(port), str(user), str(password), str(channel))
    with _FRAME_BUFFERS_LOCK:
        buffer = _FRAME_BUFFERS.get(key)
        if buffer is None or not buffer._thread.is_alive():
            buffer = RTSPFrameBuffer(ip, user, password, port, channel)
            _FRAME_BUFFERS[key] = buffer
        return buffer


def _capture_rtsp_snapshot(ip, user, password):
    try:
        import cv2
    except ImportError:
        print(
            "[SNAPSHOT XATO] RTSP fallback uchun OpenCV o'rnatilmagan. "
            "O'rnatish: python -m pip install opencv-python-headless",
            flush=True,
        )
        return None

    encoded_user = quote(user, safe="")
    encoded_password = quote(password, safe="")
    timeout_params = []
    if hasattr(cv2, "CAP_PROP_OPEN_TIMEOUT_MSEC"):
        timeout_params.extend((cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 2000))
    if hasattr(cv2, "CAP_PROP_READ_TIMEOUT_MSEC"):
        timeout_params.extend((cv2.CAP_PROP_READ_TIMEOUT_MSEC, 4000))
    for channel in ("102", "101"):
        url = (
            f"rtsp://{encoded_user}:{encoded_password}@{ip}:554/"
            f"Streaming/Channels/{channel}"
        )
        display_url = f"rtsp://<redacted>@{ip}:554/Streaming/Channels/{channel}"
        capture = None
        read_ok = False
        frame = None
        opened = False
        try:
            capture = cv2.VideoCapture()
            with _RTSP_OPTIONS_LOCK:
                previous_options = os.environ.get("OPENCV_FFMPEG_CAPTURE_OPTIONS")
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
                try:
                    if timeout_params:
                        opened = capture.open(url, cv2.CAP_FFMPEG, timeout_params)
                    else:
                        opened = capture.open(url, cv2.CAP_FFMPEG)
                finally:
                    if previous_options is None:
                        os.environ.pop("OPENCV_FFMPEG_CAPTURE_OPTIONS", None)
                    else:
                        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = previous_options
            if not opened:
                print(f"[SNAPSHOT XATO] RTSP ulanish ochilmadi; URL={display_url}", flush=True)
                continue
            read_ok, frame = capture.read()
            if not read_ok or frame is None:
                print(f"[SNAPSHOT] Birinchi kadr bo'sh; 0.2 soniyada qayta uriniladi; URL={display_url}", flush=True)
                time.sleep(0.2)
                read_ok, frame = capture.read()
        except Exception as exc:
            print(
                f"[SNAPSHOT XATO] RTSP so'rovi bajarilmadi; URL={display_url}; "
                f"{type(exc).__name__}",
                flush=True,
            )
        finally:
            if capture is not None:
                capture.release()
        if not read_ok or frame is None:
            print(f"[SNAPSHOT XATO] RTSP kadr olinmadi; URL={display_url}", flush=True)
            continue
        encode_ok, encoded = cv2.imencode(".jpg", frame)
        if not encode_ok:
            print(f"[SNAPSHOT XATO] RTSP kadri JPEG qilinmadi; URL={display_url}", flush=True)
            continue
        image = encoded.tobytes()
        if not image.startswith(b"\xff\xd8") or len(image) > 5 * 1024 * 1024:
            print(
                f"[SNAPSHOT XATO] RTSP JPEG javobi yaroqsiz ({len(image)} bayt); "
                f"URL={display_url}",
                flush=True,
            )
            continue
        print(f"[SNAPSHOT RTSP OK] URL={display_url}; JPEG={len(image)} bayt", flush=True)
        return image
    return None


def capture_snapshot(ip, port, user, password, channel=1, timeout=(2, 4)):
    """Prefer a single-frame RTSP capture; use HTTP picture URLs as fallback."""
    if not ip or not user or not password:
        print("[SNAPSHOT XATO] Terminal ulanish sozlamalari to'liq emas.", flush=True)
        return None

    with _RTSP_LOCK:
        image = _capture_rtsp_snapshot(ip, user, password)
    if image:
        return image

    print("[SNAPSHOT] RTSP ishlamadi; HTTP picture endpointlariga o'tilmoqda.", flush=True)
    base_url = f"http://{ip}:{port}/ISAPI/Streaming/channels"
    urls = (
        f"{base_url}/101/picture",
        f"{base_url}/1/picture",
        f"{base_url}/102/picture",
        f"{base_url}/101/picture?videoResolutionWidth=640&videoResolutionHeight=480",
    )
    auth = HTTPDigestAuth(user, password)
    with requests.Session() as session:
        for url in urls:
            try:
                response = session.get(url, auth=auth, timeout=timeout)
            except requests.RequestException as exc:
                print(
                    f"[SNAPSHOT XATO] URL={url} so'rov bajarilmadi: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                continue
            if response.status_code != 200:
                print(
                    f"[SNAPSHOT XATO] HTTP {response.status_code}; URL={url}",
                    flush=True,
                )
                continue
            image = response.content
            if not image or len(image) > 5 * 1024 * 1024 or not image.startswith(b"\xff\xd8"):
                print(
                    f"[SNAPSHOT XATO] Javob JPEG emas yoki hajmi yaroqsiz "
                    f"({len(image)} bayt); URL={url}",
                    flush=True,
                )
                continue
            print(
                f"[SNAPSHOT OK] URL={url}; JPEG={len(image)} bayt",
                flush=True,
            )
            return image
    return None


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

    fallback_name = str(emp_no)[:32]
    if "nameerror" in resp.text.lower() and payload["UserInfo"]["name"] != fallback_name:
        payload["UserInfo"]["name"] = fallback_name
        resp = requests.post(
            url,
            json=payload,
            auth=HTTPDigestAuth(username, password),
            timeout=timeout,
        )
        if _response_ok(resp):
            return True, resp.status_code, resp.text

    url_mod = f"http://{ip}:{port}/ISAPI/AccessControl/UserInfo/Modify?format=json"
    resp = requests.put(
        url_mod,
        json=payload,
        auth=HTTPDigestAuth(username, password),
        timeout=timeout,
    )
    if not _response_ok(resp) and "nameerror" in resp.text.lower() and payload["UserInfo"]["name"] != fallback_name:
        payload["UserInfo"]["name"] = fallback_name
        resp = requests.put(
            url_mod,
            json=payload,
            auth=HTTPDigestAuth(username, password),
            timeout=timeout,
        )
    text = resp.text if _response_ok(resp) else f"{resp.text} (URL: {url_mod})"
    return _response_ok(resp), resp.status_code, text


def sync_face_photo(ip, port, emp_no, photo_bytes, username=None, password=None, timeout=12, model=None):
    """Yuz rasmini standart FaceDataRecord va FDSetUp formatlarida yuklash."""
    if not photo_bytes:
        return False, 0, "No photo bytes"

    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p

    face_record = {
        "faceLibType": "blackFD",
        "FDID": "1",
        "FPID": str(emp_no),
    }
    upload_attempts = (
        (
            requests.post,
            f"http://{ip}:{port}/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json",
            "FaceDataRecord",
            "FaceImage",
            None,
        ),
        (
            requests.post,
            f"http://{ip}:{port}/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json",
            "FaceData",
            "img",
            None,
        ),
    )
    if str(model or "").strip().casefold() != "ds-k1t341cmf":
        upload_attempts += (
            (
                requests.put,
                f"http://{ip}:{port}/ISAPI/Intelligent/FDLib/FDSetUp?format=json",
                "FaceDataRecord",
                "img",
                None,
            ),
            (
                requests.put,
                f"http://{ip}:{port}/ISAPI/Intelligent/FDLib/FDSetUp?format=json",
                "FaceDataRecord",
                "FaceImage",
                None,
            ),
        )
    resp = None
    url = ""
    errors = []
    for request, url, json_part, image_part, json_filename in upload_attempts:
        files = [
            (
                json_part,
                (json_filename, json.dumps(face_record), "application/json"),
            ),
            (image_part, ("face.jpg", photo_bytes, "image/jpeg")),
        ]
        resp = request(
            url,
            files=files,
            auth=HTTPDigestAuth(username, password),
            timeout=timeout,
        )
        if _response_ok(resp) or (
            resp.status_code == 400
            and "deviceuseralreadyexistface" in resp.text.lower()
        ):
            break
        method = "PUT" if request is requests.put else "POST"
        errors.append(
            f"{method} {url} parts={json_part}/{image_part} "
            f"HTTP {resp.status_code}: {resp.text[:240]}"
        )
    if resp is None:
        return False, 0, "Face upload did not run"
    ok = _response_ok(resp)
    text = resp.text if ok else "; ".join(errors) + f" (URL: {url})"
    return ok, resp.status_code, text


def sync_person(ip, port, emp_no, full_name, photo_bytes=None, username=None, password=None, model=None):
    """Foydalanuvchi + (agar bo'lsa) yuz rasmini bitta chaqiruvda yuklash."""
    ok, code, text = sync_user_info(ip, port, emp_no, full_name, username=username, password=password)
    if not ok:
        return False, f"UserInfo error ({code}): {text}"

    if photo_bytes:
        f_ok, f_code, f_text = sync_face_photo(
            ip, port, emp_no, photo_bytes, username=username, password=password, model=model
        )
        if not f_ok:
            if f_code == 400 and "deviceuseralreadyexistface" in f_text.lower():
                return True, "Face already exists on terminal"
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


def _find_face_url(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() == 'faceurl' and isinstance(child, str) and child:
                return child
        for child in value.values():
            result = _find_face_url(child)
            if result:
                return result
    elif isinstance(value, list):
        for child in value:
            result = _find_face_url(child)
            if result:
                return result
    return None


def _search_face_url(ip, port, employee_no, auth, timeout):
    url = f"http://{ip}:{port}/ISAPI/Intelligent/FDLib/FDSearch?format=json"
    payload = {
        "searchResultPosition": 0,
        "maxResults": 1,
        "faceLibType": "blackFD",
        "FDID": "1",
        "FPID": str(employee_no),
    }
    resp = requests.post(url, json=payload, auth=auth, timeout=timeout)
    resp.raise_for_status()
    result = resp.json()
    if not _response_ok(resp):
        raise RuntimeError(f"Hikvision face search failed: HTTP {resp.status_code}")
    return _find_face_url(result)


def fetch_user_face(ip, port, face_url=None, timeout=10, username=None, password=None, employee_no=None):
    """Terminaldagi yuz rasmini faceURL yoki FDSearch orqali JPEG bytes sifatida oladi."""
    if username is None or password is None:
        u, p = _credentials()
        username = username or u
        password = password or p
    auth = HTTPDigestAuth(username, password)
    if not face_url and employee_no:
        face_url = _search_face_url(ip, port, employee_no, auth, timeout)
    if not face_url:
        return None

    base = f"http://{ip}:{port}"
    parsed = urlparse(face_url)
    if parsed.scheme:
        try:
            parsed_port = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid Hikvision face URL port") from exc
    else:
        parsed_port = None
    if parsed.scheme and (parsed.scheme != "http" or parsed.hostname != ip or parsed_port not in (None, int(port))):
        raise ValueError("Hikvision face URL points outside the configured terminal")
    full_url = face_url if parsed.scheme else base + (face_url if face_url.startswith("/") else "/" + face_url)
    resp = requests.get(full_url, auth=auth, timeout=timeout, allow_redirects=False)
    if resp.status_code in (400, 404):
        return None
    resp.raise_for_status()
    if len(resp.content) > 5 * 1024 * 1024 or not resp.content.startswith(b"\xff\xd8"):
        raise ValueError(f"Hikvision face response is not JPEG (HTTP {resp.status_code})")
    return resp.content
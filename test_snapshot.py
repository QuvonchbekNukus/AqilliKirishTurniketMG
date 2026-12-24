import os
import sys
import time

from config import load_env

load_env()

from hikvision import capture_snapshot


def main():
    ip = os.environ.get("HIK_ENTRY_IP")
    port = os.environ.get("HIK_ENTRY_PORT", "80")
    username = os.environ.get("HIK_USER")
    password = os.environ.get("HIK_PASSWORD")
    if not all((ip, username, password)):
        print("[SNAPSHOT XATO] .env da HIK_ENTRY_IP, HIK_USER yoki HIK_PASSWORD yo'q.")
        return 2
    try:
        port = int(port)
    except ValueError:
        print("[SNAPSHOT XATO] HIK_ENTRY_PORT butun son bo'lishi kerak.")
        return 2

    started = time.perf_counter()
    image = capture_snapshot(ip, port, username, password, timeout=(2, 4))
    elapsed_ms = (time.perf_counter() - started) * 1000
    if image is None:
        print(f"[SNAPSHOT XATO] Rasm olinmadi; vaqt={elapsed_ms:.0f} ms.")
        return 1
    print(f"[SNAPSHOT OK] JPEG={len(image)} bayt; vaqt={elapsed_ms:.0f} ms.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

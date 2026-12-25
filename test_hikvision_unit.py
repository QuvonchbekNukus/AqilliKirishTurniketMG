import contextlib
import io
import json
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
import fr_listener
import hikvision


class HikvisionSyncTests(unittest.TestCase):
    def test_fdsearch_uses_supported_top_level_parameters(self):
        response = Mock(
            status_code=200,
            text='{"statusCode":1,"subStatusCode":"ok"}',
        )
        response.json.return_value = {
            "statusCode": 1,
            "subStatusCode": "ok",
            "MatchList": [{"faceURL": "/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json"}],
        }
        with patch.object(hikvision.requests, "post", return_value=response) as post:
            face_url = hikvision._search_face_url(
                "127.0.0.1", 80, "123", object(), 2
            )

        payload = post.call_args.kwargs["json"]
        self.assertEqual(
            payload,
            {
                "searchResultPosition": 0,
                "maxResults": 1,
                "faceLibType": "blackFD",
                "FDID": "1",
                "FPID": "123",
            },
        )
        self.assertEqual(
            face_url, "/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json"
        )

    def test_fdsearch_without_face_returns_none(self):
        response = Mock(
            status_code=200,
            text='{"statusCode":1,"subStatusCode":"ok"}',
        )
        response.json.return_value = {"statusCode": 1, "subStatusCode": "ok"}
        with patch.object(hikvision.requests, "post", return_value=response):
            self.assertIsNone(
                hikvision._search_face_url("127.0.0.1", 80, "123", object(), 2)
            )

    def test_existing_face_is_idempotent_success(self):
        duplicate = json.dumps({"subStatusCode": "deviceUserAlreadyExistFace"})
        with (
            patch.object(hikvision, "sync_user_info", return_value=(True, 200, "OK")),
            patch.object(
                hikvision,
                "sync_face_photo",
                return_value=(False, 400, duplicate),
            ),
        ):
            self.assertEqual(
                hikvision.sync_person("127.0.0.1", 80, "123", "Test", b"jpeg"),
                (True, "Face already exists on terminal"),
            )

    def test_face_upload_uses_queryless_standard_face_data_record(self):
        response = Mock(status_code=200, text='{"statusCode":1,"subStatusCode":"ok"}')
        with patch.object(hikvision.requests, "post", return_value=response) as post:
            result = hikvision.sync_face_photo(
                "127.0.0.1", 80, "123", b"\xff\xd8jpeg", "test", "test"
            )

        self.assertTrue(result[0])
        self.assertEqual(
            post.call_args.args[0],
            "http://127.0.0.1:80/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json",
        )
        parts = post.call_args.kwargs["files"]
        self.assertEqual([name for name, _ in parts], ["FaceDataRecord", "FaceImage"])
        self.assertIsNone(parts[0][1][0])
        self.assertEqual(json.loads(parts[0][1][1])["FPID"], "123")

    def test_face_upload_tries_face_data_img_format(self):
        error = Mock(
            status_code=400,
            text='{"subStatusCode":"badJsonContent"}',
        )
        success = Mock(
            status_code=200,
            text='{"statusCode":1,"subStatusCode":"ok"}',
        )
        with patch.object(
            hikvision.requests, "post", side_effect=(error, success)
        ) as post:
            result = hikvision.sync_face_photo(
                "127.0.0.1", 80, "2", b"\xff\xd8jpeg", "test", "test"
            )

        self.assertTrue(result[0])
        parts = post.call_args_list[1].kwargs["files"]
        self.assertEqual([name for name, _ in parts], ["FaceData", "img"])
        self.assertEqual(parts[0][1][2], "application/json")
        self.assertEqual(json.loads(parts[0][1][1])["FPID"], "2")

    def test_ds_k1t341cmf_skips_legacy_fd_setup_fallbacks(self):
        error = Mock(status_code=400, text='{"subStatusCode":"badJsonContent"}')
        with (
            patch.object(hikvision.requests, "post", return_value=error) as post,
            patch.object(hikvision.requests, "put") as put,
        ):
            result = hikvision.sync_face_photo(
                "127.0.0.1", 80, "123", b"\xff\xd8jpeg", "test", "test",
                model="DS-K1T341CMF",
            )

        self.assertFalse(result[0])
        self.assertEqual(post.call_count, 2)
        put.assert_not_called()
        self.assertIn(
            "http://127.0.0.1:80/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json",
            result[2],
        )

    def test_face_upload_falls_back_to_queryless_fd_setup(self):
        setup_error = Mock(
            status_code=400,
            text='{"subStatusCode":"badJsonContent"}',
        )
        upload_success = Mock(
            status_code=200,
            text='{"statusCode":1,"subStatusCode":"ok"}',
        )
        with (
            patch.object(hikvision.requests, "post", return_value=setup_error),
            patch.object(hikvision.requests, "put", return_value=upload_success) as put,
        ):
            result = hikvision.sync_face_photo(
                "127.0.0.1", 80, "123", b"\xff\xd8jpeg", "test", "test"
            )

        self.assertTrue(result[0])
        self.assertEqual(
            put.call_args.args[0],
            "http://127.0.0.1:80/ISAPI/Intelligent/FDLib/FDSetUp?format=json",
        )
        parts = put.call_args.kwargs["files"]
        self.assertEqual([name for name, _ in parts], ["FaceDataRecord", "img"])

    def test_fd_setup_tries_face_image_when_img_is_rejected(self):
        error = Mock(
            status_code=400,
            text='{"subStatusCode":"badJsonContent"}',
        )
        success = Mock(
            status_code=200,
            text='{"statusCode":1,"subStatusCode":"ok"}',
        )
        with (
            patch.object(hikvision.requests, "post", return_value=error),
            patch.object(
                hikvision.requests, "put", side_effect=(error, success)
            ) as put,
        ):
            result = hikvision.sync_face_photo(
                "127.0.0.1", 80, "123", b"\xff\xd8jpeg", "test", "test"
            )

        self.assertTrue(result[0])
        parts = put.call_args.kwargs["files"]
        self.assertEqual([name for name, _ in parts], ["FaceDataRecord", "FaceImage"])

    def test_user_info_retries_unsupported_name_with_reference(self):
        name_error = Mock(
            status_code=400,
            text='{"subStatusCode":"nameError","errorMsg":"name"}',
        )
        success = Mock(status_code=200, text='{"statusCode":1,"subStatusCode":"ok"}')
        with patch.object(
            hikvision.requests, "post", side_effect=(name_error, success)
        ) as post:
            result = hikvision.sync_user_info(
                "127.0.0.1", 80, "123", "Unsupported long display name",
                username="u", password="p",
            )

        self.assertTrue(result[0])
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[1].kwargs["json"]["UserInfo"]["name"], "123")

    def test_missing_face_image_returns_none(self):
        response = Mock(status_code=404)
        with (
            patch.object(hikvision, "_search_face_url", return_value="/missing.jpg"),
            patch.object(hikvision.requests, "get", return_value=response),
        ):
            self.assertIsNone(
                hikvision.fetch_user_face(
                    "127.0.0.1",
                    80,
                    username="test",
                    password="test",
                    employee_no="123",
                )
            )

    def test_rtsp_retries_one_empty_frame_and_releases_capture(self):
        frame = object()
        capture = Mock()
        capture.open.return_value = True
        capture.read.side_effect = [(False, None), (True, frame)]
        encoded = Mock()
        encoded.tobytes.return_value = b"\xff\xd8test"
        cv2 = SimpleNamespace(
            VideoCapture=Mock(return_value=capture),
            CAP_FFMPEG=1,
            CAP_PROP_OPEN_TIMEOUT_MSEC=2,
            CAP_PROP_READ_TIMEOUT_MSEC=3,
            imencode=Mock(return_value=(True, encoded)),
        )
        with (
            patch.dict(sys.modules, {"cv2": cv2}),
            patch.object(hikvision.time, "sleep"),
        ):
            image = hikvision._capture_rtsp_snapshot("127.0.0.1", "test", "test")

        self.assertEqual(image, b"\xff\xd8test")
        self.assertEqual(capture.read.call_count, 2)
        capture.release.assert_called_once_with()

    def test_rtsp_captures_are_serialized(self):
        active = 0
        max_active = 0
        state_lock = threading.Lock()

        def capture(*_args):
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.03)
            with state_lock:
                active -= 1
            return b"\xff\xd8test"

        results = []
        with patch.object(hikvision, "_capture_rtsp_snapshot", side_effect=capture):
            workers = [
                threading.Thread(
                    target=lambda: results.append(
                        hikvision.capture_snapshot("127.0.0.1", 80, "test", "test")
                    )
                )
                for _ in range(2)
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

        self.assertEqual(results, [b"\xff\xd8test", b"\xff\xd8test"])
        self.assertEqual(max_active, 1)


class DoorOpenDebounceTests(unittest.TestCase):
    def setUp(self):
        with fr_listener._LAST_DOOR_OPEN_LOCK:
            fr_listener._LAST_DOOR_OPEN_AT.clear()

    def tearDown(self):
        with fr_listener._LAST_DOOR_OPEN_LOCK:
            fr_listener._LAST_DOOR_OPEN_AT.clear()

    def test_first_signal_claims_and_same_terminal_is_cooled_down(self):
        terminal = {"device_id": "terminal-1", "ip": "127.0.0.1", "port": 80}
        with patch.object(fr_listener.time, "monotonic", side_effect=(1.0, 2.0, 3.6)):
            self.assertEqual(fr_listener._claim_door_open(terminal), 1.0)
            self.assertIsNone(fr_listener._claim_door_open(terminal))
            self.assertEqual(fr_listener._claim_door_open(terminal), 3.6)

    def test_different_terminals_have_independent_cooldowns(self):
        first = {"device_id": "terminal-1", "ip": "127.0.0.1", "port": 80}
        second = {"device_id": "terminal-2", "ip": "127.0.0.2", "port": 80}
        with patch.object(fr_listener.time, "monotonic", side_effect=(10.0, 10.1)):
            self.assertEqual(fr_listener._claim_door_open(first), 10.0)
            self.assertEqual(fr_listener._claim_door_open(second), 10.1)


class SyncedPeopleCacheTests(unittest.TestCase):
    def setUp(self):
        with fr_listener._SYNCED_PEOPLE_LOCK:
            fr_listener._SYNCED_PEOPLE.clear()

    def tearDown(self):
        with fr_listener._SYNCED_PEOPLE_LOCK:
            fr_listener._SYNCED_PEOPLE.clear()

    def test_unchanged_person_is_current_only_for_same_device_and_timestamp(self):
        fr_listener._remember_synced_person("device-1", "2", 100)

        self.assertIn(("device-1", "2", 100), fr_listener._SYNCED_PEOPLE)
        self.assertTrue(fr_listener._person_sync_was_tracked("device-1", "2"))
        self.assertTrue(fr_listener._person_sync_is_current("device-1", "2", 100))
        self.assertFalse(fr_listener._person_sync_is_current("device-1", "2", 101))
        self.assertFalse(fr_listener._person_sync_is_current("device-2", "2", 100))

    def test_sync_resends_only_after_updated_at_changes(self):
        class StopSync(BaseException):
            pass

        base_person = {
            "id": "person-2",
            "reference": "2",
            "full_name": "Jasurbek",
            "active": 1,
            "photo": None,
            "photo_path": "users/2.jpg",
            "updated_at": 100,
        }
        edited_person = dict(base_person, updated_at=101)
        db = Mock()
        db.all.side_effect = [[base_person], [base_person], [edited_person]]
        terminal = {
            "device_id": "device-1",
            "name": "Kirish terminali",
            "model": "DS-K1T341CMF",
            "ip": "127.0.0.1",
            "port": 80,
            "username": "test",
            "password": "test",
        }
        remote_users = [{"employeeNo": "2", "name": "Other", "faceURL": "/face"}]
        with (
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(fr_listener, "_get_system_user_id", return_value="system"),
            patch.object(fr_listener.hikvision, "fetch_all_users", return_value=remote_users),
            patch.object(fr_listener.hikvision, "sync_person", return_value=(True, "OK")) as sync,
            patch.object(fr_listener, "read_profile_photo", return_value=b"profile-jpeg"),
            patch.object(fr_listener.time, "sleep", side_effect=[None, None, StopSync]),
            redirect_stdout(io.StringIO()) as output,
        ):
            with self.assertRaises(StopSync):
                fr_listener.sync_terminal_users(terminal)

        self.assertEqual(sync.call_count, 2)
        self.assertEqual(
            [call.args[4] for call in sync.call_args_list],
            [b"profile-jpeg", b"profile-jpeg"],
        )
        self.assertEqual(
            [call.kwargs["model"] for call in sync.call_args_list],
            ["DS-K1T341CMF", "DS-K1T341CMF"],
        )
        self.assertEqual(output.getvalue().count("Platformadan terminalga yuborildi"), 2)

    def test_sync_sends_master_photo_to_each_terminal_independently(self):
        class StopSync(BaseException):
            pass

        person = {
            "id": "person-2",
            "reference": "2",
            "full_name": "Jasurbek",
            "active": 1,
            "photo": None,
            "photo_path": "users/2.jpg",
            "updated_at": 100,
        }
        terminals = [
            {
                "device_id": "entry-device",
                "name": "Kirish terminali",
                "ip": "10.10.50.158",
                "port": 80,
                "username": "test",
                "password": "test",
            },
            {
                "device_id": "exit-device",
                "name": "Chiqish terminali",
                "ip": "10.10.50.169",
                "port": 80,
                "username": "test",
                "password": "test",
            },
        ]
        sync = Mock(return_value=(True, "OK"))
        with (
            patch.object(fr_listener, "read_profile_photo", return_value=b"profile-jpeg"),
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(Mock(all=Mock(return_value=[person])))),
            patch.object(fr_listener, "_get_system_user_id", return_value="system"),
            patch.object(fr_listener.hikvision, "fetch_all_users", return_value=[]),
            patch.object(fr_listener.hikvision, "sync_person", sync),
            patch.object(fr_listener.time, "sleep", side_effect=StopSync),
        ):
            for terminal in terminals:
                with self.assertRaises(StopSync):
                    fr_listener.sync_terminal_users(terminal)

        self.assertEqual(sync.call_count, 2)
        self.assertEqual(
            [(call.args[0], call.args[4]) for call in sync.call_args_list],
            [("10.10.50.158", b"profile-jpeg"), ("10.10.50.169", b"profile-jpeg")],
        )
        self.assertTrue(fr_listener._person_sync_is_current("entry-device", "2", 100))
        self.assertTrue(fr_listener._person_sync_is_current("exit-device", "2", 100))

    def test_terminal_only_people_are_deleted_not_imported(self):
        class StopSync(BaseException):
            pass

        db = Mock()
        db.all.return_value = []
        terminal = {
            "device_id": "device-1",
            "name": "Kirish terminali",
            "ip": "127.0.0.1",
            "port": 80,
            "username": "test",
            "password": "test",
        }
        remote_users = [{"employeeNo": "terminal-only", "name": "Terminal User"}]
        with (
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(fr_listener, "_get_system_user_id", return_value="system"),
            patch.object(fr_listener.hikvision, "fetch_all_users", return_value=remote_users),
            patch.object(fr_listener.hikvision, "delete_person", return_value=(True, 200, "OK")) as delete,
            patch.object(fr_listener.hikvision, "sync_person") as sync,
            patch.object(fr_listener.time, "sleep", side_effect=StopSync),
        ):
            with self.assertRaises(StopSync):
                fr_listener.sync_terminal_users(terminal)

        delete.assert_called_once_with(
            "127.0.0.1", 80, "terminal-only", username="test", password="test"
        )
        sync.assert_not_called()
        self.assertFalse(any("INSERT INTO people" in str(call) for call in db.write.call_args_list))


class ExitTerminalTests(unittest.TestCase):
    def setUp(self):
        fr_listener._SEEN_SERIALS.clear()

    def test_terminal_settings_load_from_device_position(self):
        db = Mock()
        db.all.return_value = [
            {
                "device_id": "exit-device",
                "label": "Chiqish terminali",
                "model": "DS-K1T341CMF",
                "ip": "192.0.2.20",
                "port": 80,
                "position": -1,
                "username": "terminal-user",
                "password": "terminal-password",
            }
        ]
        with patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)):
            terminals = fr_listener._load_terminals()

        exit_terminal = next(terminal for terminal in terminals if terminal["direction"] == "exit")
        self.assertEqual(exit_terminal["device_id"], "exit-device")
        self.assertEqual(exit_terminal["ip"], "192.0.2.20")
        self.assertEqual(exit_terminal["position"], -1)
        self.assertEqual(exit_terminal["model"], "DS-K1T341CMF")

    def _handle_exit_event(
        self,
        person,
        sub_type,
        door_result=(True, 200, ""),
        employee_no="__default__",
        snapshot_bytes=b"\xff\xd8snapshot",
        store_mock=None,
        rtsp_mock=None,
        capture_mock=None,
    ):
        db = Mock()
        db.one.return_value = person
        terminal = {
            "device_id": "exit-device",
            "name": "Chiqish terminali",
            "ip": "10.10.50.169",
            "port": 80,
            "direction": "exit",
            "position": -1,
            "username": "terminal-user",
            "password": "terminal-password",
        }
        frame_buffer = Mock()
        terminal["frame_buffer"] = frame_buffer
        event_data = {
            "eventState": "active",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": sub_type,
                "employeeNoString": (
                    person["reference"] if person else "unknown-ref"
                ) if employee_no == "__default__" else employee_no,
            },
        }
        door_open = Mock(return_value=door_result)
        emit_log = Mock()
        store_mock = store_mock or Mock(return_value=("events/event.jpg", True))
        rtsp_mock = rtsp_mock or Mock()
        capture_mock = capture_mock or Mock()
        with (
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(fr_listener, "_get_system_user_id", return_value="system-user"),
            patch.object(fr_listener, "_get_or_register_device_id", return_value="exit-device"),
            patch.object(fr_listener.hikvision, "open_door", door_open),
            patch.object(fr_listener.hikvision, "get_rtsp_frame_buffer", rtsp_mock),
            patch.object(fr_listener.hikvision, "capture_snapshot", capture_mock),
            patch.object(fr_listener, "store_first_event_snapshot", store_mock),
            patch.object(fr_listener, "_queue_access_log"),
            patch.object(fr_listener, "_emit_access_log", emit_log),
        ):
            fr_listener.handle_event(
                terminal,
                event_data,
                snapshot_bytes=snapshot_bytes,
                live_stream=True,
                serial_claimed=True,
            )
        frame_buffer.get_latest_jpeg.assert_not_called()
        return db, door_open, emit_log

    def test_known_exit_face_opens_door_and_leaves_snapshot_none(self):
        person = {
            "id": "person-2",
            "full_name": "Jasurbek",
            "reference": "2",
            "active": 1,
        }
        store_mock = Mock()
        rtsp_mock = Mock()
        capture_mock = Mock()
        thread = Mock()
        with patch.object(fr_listener.threading, "Thread", return_value=thread):
            db, door_open, emit_log = self._handle_exit_event(
                person,
                75,
                store_mock=store_mock,
                rtsp_mock=rtsp_mock,
                capture_mock=capture_mock,
            )
        event_args = db.write.call_args_list[0].args[1]
        meta_args = db.write.call_args_list[1].args[1]

        door_open.assert_called_once()
        self.assertEqual(emit_log.call_args.args[0]["holat"], "chiqish aniqlandi")
        self.assertEqual(
            event_args[1:4],
            ("person-2", "exit", "Chiqish: tanilgan xodim; Harorat: qayd etilmadi"),
        )
        self.assertIn("'recorded'", db.write.call_args_list[0].args[0])
        self.assertEqual(meta_args[1], "exit-device")
        self.assertIn("minor_code,snapshot,snapshot_path,temperature", db.write.call_args_list[1].args[0])
        store_mock.assert_not_called()
        rtsp_mock.assert_not_called()
        capture_mock.assert_not_called()
        thread.start.assert_not_called()

    def test_known_entry_face_opens_door_and_records_active_person(self):
        person = {
            "id": "person-1",
            "full_name": "Ali",
            "reference": "1",
            "active": 1,
        }
        db = Mock()
        db.one.return_value = person
        terminal = {
            "device_id": "entry-device",
            "name": "Kirish terminali",
            "ip": "127.0.0.1",
            "port": 80,
            "direction": "entry",
            "position": 1,
            "username": "terminal-user",
            "password": "terminal-password",
        }
        event_data = {
            "eventState": "active",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 75,
                "employeeNoString": "1",
            },
        }
        door_open = Mock(return_value=(True, 200, "OK"))
        with (
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(fr_listener, "_get_system_user_id", return_value="system-user"),
            patch.object(fr_listener, "_get_or_register_device_id", return_value="entry-device"),
            patch.object(fr_listener.hikvision, "open_door", door_open),
            patch.object(fr_listener, "_queue_access_log"),
        ):
            result = fr_listener.handle_event(
                terminal, event_data, live_stream=True, serial_claimed=True
            )

        door_open.assert_called_once()
        event_values = db.write.call_args_list[0].args[1]
        self.assertEqual(event_values[1:4], (
            "person-1",
            "entry",
            "Kirish: tanilgan xodim; Harorat: qayd etilmadi",
        ))
        self.assertIn("'recorded'", db.write.call_args_list[0].args[0])
        self.assertEqual(db.write.call_args_list[1].args[1][1], "entry-device")
        self.assertEqual(result["event_id"], event_values[0])

    def test_unknown_subtype_75_is_not_recorded_or_opened(self):
        db, door_open, _ = self._handle_exit_event(None, 75)

        door_open.assert_not_called()
        db.write.assert_not_called()

    def test_unknown_exit_face_failure_is_not_recorded_or_opened(self):
        store_mock = Mock()
        rtsp_mock = Mock()
        capture_mock = Mock()
        db, door_open, _ = self._handle_exit_event(
            None,
            76,
            store_mock=store_mock,
            rtsp_mock=rtsp_mock,
            capture_mock=capture_mock,
        )
        door_open.assert_not_called()
        db.write.assert_not_called()
        store_mock.assert_not_called()
        rtsp_mock.assert_not_called()
        capture_mock.assert_not_called()

    def test_known_employee_subtype_76_is_not_recorded_or_opened(self):
        person = {
            "id": "person-2",
            "full_name": "Jasurbek",
            "reference": "2",
            "active": 1,
        }
        db, door_open, _ = self._handle_exit_event(person, 76)

        door_open.assert_not_called()
        db.write.assert_not_called()

    def test_unknown_exit_without_employee_number_is_logged_without_snapshot(self):
        thread = Mock()
        rtsp_mock = Mock()
        capture_mock = Mock()
        with patch.object(fr_listener.threading, "Thread", return_value=thread):
            db, door_open, _ = self._handle_exit_event(
                None,
                76,
                employee_no="",
                snapshot_bytes=None,
                rtsp_mock=rtsp_mock,
                capture_mock=capture_mock,
            )

        door_open.assert_not_called()
        db.write.assert_not_called()
        rtsp_mock.assert_not_called()
        capture_mock.assert_not_called()
        thread.start.assert_not_called()

    def test_face_failure_is_not_dispatched_as_remote_domophone_open(self):
        terminal = {
            "device_id": "entry-device",
            "name": "Kirish terminali",
            "ip": "127.0.0.1",
            "port": 80,
            "direction": "entry",
            "position": 1,
        }
        event_data = {
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 76,
                "currentVerifyMode": "invalid",
            }
        }
        with (
            patch.object(fr_listener, "handle_event") as handle,
            patch.object(fr_listener.threading, "Thread") as thread,
            patch.object(fr_listener, "_claim_door_open") as door_claim,
        ):
            fr_listener._dispatch_stream_event(terminal, event_data)

        handle.assert_called_once()
        thread.assert_not_called()
        door_claim.assert_not_called()

    def test_exit_domophone_event_is_dispatched_for_recording(self):
        terminal = {
            "device_id": "exit-device",
            "name": "Chiqish terminali",
            "ip": "10.10.50.169",
            "port": 80,
            "direction": "exit",
            "position": -1,
            "username": "terminal-user",
            "password": "terminal-password",
        }
        event_data = {
            "eventState": "active",
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 21,
                "serialNo": "exit-domophone-event",
            },
        }
        with (
            patch.object(fr_listener, "handle_event") as handle,
            patch.object(fr_listener.threading, "Thread") as thread,
            patch.object(fr_listener, "_claim_seen_serial") as claim,
        ):
            self.assertIsNone(fr_listener._dispatch_stream_event(terminal, event_data))

        handle.assert_not_called()
        thread.assert_called_once()
        claim.assert_called_once()

    def test_exit_terminal_listener_never_starts_rtsp_buffer(self):
        class StopListen(BaseException):
            pass

        terminal = {
            "device_id": "exit-device",
            "name": "Chiqish terminali",
            "ip": "10.10.50.169",
            "port": 80,
            "direction": "exit",
            "position": -1,
            "username": "terminal-user",
            "password": "terminal-password",
        }
        rtsp_mock = Mock()
        with (
            patch.object(fr_listener.hikvision, "get_rtsp_frame_buffer", rtsp_mock),
            patch.object(fr_listener, "_get_or_register_device_id", return_value="exit-device"),
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(Mock())),
            patch.object(fr_listener.requests, "get", side_effect=StopListen),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(StopListen):
                fr_listener.listen_terminal(terminal)

        rtsp_mock.assert_not_called()
        self.assertNotIn("frame_buffer", terminal)

    def test_entry_terminal_listener_starts_rtsp_buffer(self):
        class StopListen(BaseException):
            pass

        terminal = {
            "device_id": "entry-device",
            "name": "Kirish terminali",
            "ip": "10.10.50.158",
            "port": 80,
            "direction": "entry",
            "position": 1,
            "username": "terminal-user",
            "password": "terminal-password",
        }
        rtsp_mock = Mock(return_value=Mock())
        with (
            patch.object(fr_listener.hikvision, "get_rtsp_frame_buffer", rtsp_mock),
            patch.object(fr_listener, "_get_or_register_device_id", return_value="entry-device"),
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(Mock())),
            patch.object(fr_listener.requests, "get", side_effect=StopListen),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(StopListen):
                fr_listener.listen_terminal(terminal)

        rtsp_mock.assert_called_once_with(
            "10.10.50.158", "terminal-user", "terminal-password", port=80
        )

    def test_exit_domophone_never_uses_rtsp_or_snapshot(self):
        db = Mock()
        db.one.side_effect = [None, {"position": -1}]
        terminal = {
            "device_id": "exit-device",
            "name": "Chiqish terminali",
            "ip": "10.10.50.169",
            "port": 80,
            "direction": "exit",
            "position": -1,
            "username": "terminal-user",
            "password": "terminal-password",
            "frame_buffer": Mock(),
        }
        rtsp_mock = Mock()
        capture_mock = Mock()
        store_mock = Mock()
        output = io.StringIO()
        with (
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(fr_listener, "_get_system_user_id", return_value="system-user"),
            patch.object(fr_listener, "_get_or_register_device_id", return_value="exit-device"),
            patch.object(fr_listener.hikvision, "get_rtsp_frame_buffer", rtsp_mock),
            patch.object(fr_listener.hikvision, "capture_snapshot", capture_mock),
            patch.object(fr_listener, "store_first_event_snapshot", store_mock),
            redirect_stdout(output),
        ):
            fr_listener._record_domophone_open_event(
                terminal,
                {"AccessControllerEvent": {"subEventType": 21}},
                fr_listener.dt.datetime.now(fr_listener.TZ),
                21,
                snapshot_bytes=b"\xff\xd8ignored",
            )

        event_values = db.write.call_args_list[1].args[1]
        self.assertEqual(event_values[1:4], (
            "__unknown__",
            "exit",
            "Noma'lum shaxs chiqdi",
        ))
        self.assertIn("'recorded'", db.write.call_args_list[1].args[0])
        self.assertEqual(db.write.call_args_list[0].args[1][0], "__unknown__")
        rtsp_mock.assert_not_called()
        capture_mock.assert_not_called()
        terminal["frame_buffer"].get_latest_jpeg.assert_not_called()
        store_mock.assert_not_called()
        self.assertNotIn("[SNAPSHOT XATO]", output.getvalue())

    def test_entry_domophone_keeps_rtsp_snapshot(self):
        db = Mock()
        db.one.side_effect = [None, {"position": 1}]
        frame_buffer = Mock()
        frame_buffer.get_latest_jpeg.return_value = b"\xff\xd8entry-jpeg"
        terminal = {
            "device_id": "entry-device",
            "name": "Kirish terminali",
            "ip": "10.10.50.158",
            "port": 80,
            "direction": "entry",
            "position": 1,
            "username": "terminal-user",
            "password": "terminal-password",
            "frame_buffer": frame_buffer,
        }
        store_mock = Mock(return_value=("events/entry.jpg", True))
        with (
            patch.object(fr_listener, "database", side_effect=lambda: contextlib.nullcontext(db)),
            patch.object(fr_listener, "_get_system_user_id", return_value="system-user"),
            patch.object(fr_listener, "_get_or_register_device_id", return_value="entry-device"),
            patch.object(fr_listener, "store_first_event_snapshot", store_mock),
            redirect_stdout(io.StringIO()),
        ):
            fr_listener._record_domophone_open_event(
                terminal,
                {"AccessControllerEvent": {"subEventType": 21}},
                fr_listener.dt.datetime.now(fr_listener.TZ),
                21,
            )

        event_values = db.write.call_args_list[1].args[1]
        self.assertEqual(event_values[1:4], (
            "__unknown__",
            "entry",
            "Noma'lum shaxs kirdi",
        ))
        self.assertIn("'recorded'", db.write.call_args_list[1].args[0])
        self.assertEqual(db.write.call_args_list[0].args[1][0], "__unknown__")
        frame_buffer.get_latest_jpeg.assert_called_once_with()
        store_mock.assert_called_once()

    def test_exit_snapshot_helpers_noop(self):
        terminal = {
            "device_id": "exit-device",
            "name": "Chiqish terminali",
            "ip": "10.10.50.169",
            "port": 80,
            "direction": "exit",
            "position": -1,
            "username": "terminal-user",
            "password": "terminal-password",
            "frame_buffer": Mock(),
        }
        with (
            patch.object(fr_listener.hikvision, "get_rtsp_frame_buffer") as rtsp_mock,
            patch.object(fr_listener.hikvision, "capture_snapshot") as capture_mock,
        ):
            self.assertIsNone(fr_listener._capture_camera_snapshot(terminal))
            self.assertIsNone(fr_listener._capture_snapshot_after_stream(terminal, "evt-1"))

        rtsp_mock.assert_not_called()
        capture_mock.assert_not_called()
        terminal["frame_buffer"].get_latest_jpeg.assert_not_called()

    def test_exit_terminal_event_log_contains_requested_fields(self):
        event_data = {
            "AccessControllerEvent": {
                "majorEventType": 5,
                "subEventType": 76,
                "employeeNoString": "unknown-ref",
                "name": "Visitor",
                "currentVerifyMode": "invalid",
            }
        }
        output = io.StringIO()
        with redirect_stdout(output):
            fr_listener._log_access_controller_event(
                {"ip": "10.10.50.169"}, event_data
            )

        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "majorEventType": 5,
                "subEventType": 76,
                "employeeNoString": "unknown-ref",
                "name": "Visitor",
                "currentVerifyMode": "invalid",
            },
        )


class EventDirectionFilterTests(unittest.TestCase):
    def test_events_query_filters_by_direction(self):
        db = Mock()
        db.all.return_value = []
        today = str(app.today())

        app.events_list(db, {"from": today, "to": today, "direction": "exit"})

        sql, params = db.all.call_args.args
        self.assertIn("e.direction=?", sql)
        self.assertIn("exit", params)
        self.assertEqual(app.LOCALES["uz-Latn-x-new"]["direction"], "Yo'nalish")
        app.TEMPLATES.get_template("events.html")

    def test_events_query_only_includes_people_and_domophone_unknowns(self):
        db = Mock()
        db.all.return_value = []

        app.events_list(db, {"from": str(app.today()), "to": str(app.today())})

        sql, params = db.all.call_args.args
        self.assertIn("em.minor_code <> 76", sql)
        self.assertIn("e.person_id = '__unknown__'", sql)
        self.assertIn("Noma''lum shaxs kirdi", sql)
        self.assertIn("e.note LIKE ?", sql)
        self.assertIn("Domofon orqali eshik ochildi%", params)

    def test_events_rows_endpoint_renders_filtered_rows_without_caching(self):
        row = {
            "id": "event-1",
            "created_at": 1_700_000_000_000_000,
            "direction": "entry",
            "person_id": "person-1",
            "state": "recorded",
            "note": "Kirish: tanilgan xodim",
            "full_name": "Test Person",
            "has_photo": 0,
            "has_snapshot": 0,
        }
        db = Mock()
        db.all.return_value = [row]

        @contextlib.contextmanager
        def database_context():
            yield db

        env = {
            "PATH_INFO": "/events/rows",
            "REQUEST_METHOD": "GET",
            "HTTP_HOST": "127.0.0.1",
            "QUERY_STRING": f"from={app.today()}&to={app.today()}&direction=entry",
        }
        with (
            patch.object(app, "database", database_context),
            patch.object(app, "ensure_system_records"),
            patch.object(app, "auth", return_value={"role": "viewer", "csrf": "csrf"}),
        ):
            status, body, headers = app.handle(env)

        self.assertEqual(status, 200)
        self.assertIn(b'data-event-id="event-1"', body)
        self.assertIn(b"Test Person", body)
        self.assertIn(("Cache-Control", "private, no-store"), headers)
        sql, params = db.all.call_args.args
        self.assertIn("em.minor_code <> 76", sql)
        self.assertIn("entry", params)

    def test_events_page_polls_rows_every_two_seconds_without_modal(self):
        template = (app.ROOT / "templates" / "events.html").read_text(encoding="utf-8")
        self.assertIn("fetch('/events/rows' + window.location.search", template)
        self.assertIn("window.setInterval(refreshEvents, 2000)", template)
        self.assertNotIn("modal", template.lower())

    def test_exit_event_without_snapshot_uses_person_profile_photo(self):
        db = Mock()
        db.all.return_value = []
        today = str(app.today())
        app.events_list(db, {"from": today, "to": today, "direction": "exit"})
        sql, _ = db.all.call_args.args
        self.assertIn("LEFT JOIN people p ON e.person_id=p.id", sql)
        self.assertIn("AS has_photo", sql)

        template = app.TEMPLATES.from_string(
            "{% from 'macros.html' import avatar %}"
            "{% if x.has_snapshot %}<img src='/snapshot/{{ x.id }}'>"
            "{% else %}{{ avatar(x) }}{% endif %}"
        )
        rendered = template.render(
            x=SimpleNamespace(
                id="event-1",
                person_id="person-2",
                has_snapshot=False,
                has_photo=True,
                full_name="Jasurbek",
            )
        )

        self.assertIn('src="/photo/person-2"', rendered)

    def test_exit_event_renders_profile_photo_when_snapshot_missing(self):
        row = {
            "id": "evt-exit-1",
            "person_id": "person-2",
            "full_name": "Jasurbek",
            "category": "civilian",
            "direction": "exit",
            "state": "recorded",
            "username": "fr_system",
            "note": "Chiqish: eshik ochildi",
            "review_note": None,
            "created_at": 1_700_000_000_000_000,
            "has_photo": 1,
            "has_snapshot": 0,
        }
        status, body, _ = app.view(
            "uz-Latn-x-new",
            {"username": "admin", "role": "admin"},
            "csrf-token",
            "events",
            "events.html",
            rows=[row, dict(row, id="evt-entry-1", direction="entry")],
            persons=[],
            a="2026-01-01",
            b="2026-01-01",
            cat="all",
            state="all",
            direction="all",
            search="",
            categories=app.CATEGORIES,
            can=True,
            pg=1,
            more=False,
            extra="",
        )
        html = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn('src="/photo/person-2"', html)
        self.assertNotIn('src="/snapshot/evt-exit-1"', html)
        self.assertNotIn("<th>Manba</th>", html)
        self.assertNotIn("FR · fr_system", html)
        self.assertEqual(html.count("<th>"), 4)
        self.assertIn("<th>Sana/Vaqt</th>", html)
        self.assertIn("<th>Yo'nalish</th>", html)
        self.assertIn("<th>F.I.Sh / Holat</th>", html)
        self.assertIn("<th>Rasm</th>", html)
        self.assertIn("↙", html)
        self.assertNotIn("review-modal", html)
        self.assertNotIn("live-toast", html)
        self.assertNotIn("/events/latest-review", html)
        self.assertNotIn("/events/latest-state", html)


class RTSPFrameBufferTests(unittest.TestCase):
    def _bare_buffer(self, frame, frame_at):
        buffer = hikvision.RTSPFrameBuffer.__new__(hikvision.RTSPFrameBuffer)
        buffer.ip = "127.0.0.1"
        buffer.port = 80
        buffer.user = "test"
        buffer.password = "test"
        buffer.channel = "102"
        buffer._frame_lock = threading.Lock()
        buffer._frame = frame
        buffer._frame_at = frame_at
        return buffer

    def test_fresh_frame_is_encoded_without_snapshot_fallback(self):
        encoded = Mock()
        encoded.tobytes.return_value = b"\xff\xd8buffered"
        cv2 = SimpleNamespace(imencode=Mock(return_value=(True, encoded)))
        buffer = self._bare_buffer(object(), time.monotonic())
        with (
            patch.dict(sys.modules, {"cv2": cv2}),
            patch.object(hikvision, "capture_snapshot") as fallback,
        ):
            image = buffer.get_latest_jpeg()

        self.assertEqual(image, b"\xff\xd8buffered")
        fallback.assert_not_called()

    def test_stale_frame_uses_existing_snapshot_fallback(self):
        buffer = self._bare_buffer(object(), time.monotonic() - 5.1)
        with patch.object(
            hikvision, "capture_snapshot", return_value=b"\xff\xd8fallback"
        ) as fallback:
            image = buffer.get_latest_jpeg()

        self.assertEqual(image, b"\xff\xd8fallback")
        fallback.assert_called_once_with(
            "127.0.0.1", 80, "test", "test", channel=102
        )

    def test_stream_reconnects_after_read_failure(self):
        class StopAfterSecondWait:
            def __init__(self):
                self.waits = 0
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, seconds):
                self.waits += 1
                if self.waits == 2:
                    self.stopped = True
                return self.stopped

        captures = [Mock(), Mock()]
        for capture in captures:
            capture.open.return_value = True
            capture.read.return_value = (False, None)
        cv2 = SimpleNamespace(
            VideoCapture=Mock(side_effect=captures),
            CAP_FFMPEG=1,
            CAP_PROP_OPEN_TIMEOUT_MSEC=2,
            CAP_PROP_READ_TIMEOUT_MSEC=3,
        )
        buffer = self._bare_buffer(None, 0)
        buffer._stop = StopAfterSecondWait()

        with patch.dict(sys.modules, {"cv2": cv2}), redirect_stdout(io.StringIO()):
            buffer._capture_loop()

        self.assertEqual(cv2.VideoCapture.call_count, 2)
        for capture in captures:
            capture.release.assert_called_once_with()
        self.assertEqual(buffer._stop.waits, 2)

    def test_channel_101_is_used_when_102_cannot_open(self):
        class StopAfterWait:
            stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _seconds):
                self.stopped = True
                return True

        channel_102 = Mock()
        channel_102.open.return_value = False
        channel_101 = Mock()
        channel_101.open.return_value = True
        channel_101.read.return_value = (False, None)
        cv2 = SimpleNamespace(
            VideoCapture=Mock(side_effect=(channel_102, channel_101)),
            CAP_FFMPEG=1,
            CAP_PROP_OPEN_TIMEOUT_MSEC=2,
            CAP_PROP_READ_TIMEOUT_MSEC=3,
        )
        buffer = self._bare_buffer(None, 0)
        buffer._stop = StopAfterWait()

        with patch.dict(sys.modules, {"cv2": cv2}), redirect_stdout(io.StringIO()):
            buffer._capture_loop()

        self.assertIn("/Channels/102", channel_102.open.call_args.args[0])
        self.assertIn("/Channels/101", channel_101.open.call_args.args[0])
        channel_102.release.assert_called_once_with()
        channel_101.release.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

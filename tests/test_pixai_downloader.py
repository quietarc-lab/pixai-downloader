import struct
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from pathlib import Path
from urllib.request import Request

from pixai_downloader import (
    _download_pending,
    _original_prompt_from_parameters,
    _task_list_operation_name,
    _task_request_uses_cursor,
    _filename_base,
    compact_timestamp,
    completed_task_ids_after_date,
    completed_task_ids_for_date,
    created_date_in_jst,
    embed_xmp_bytes,
    extract_images,
    extension_from_content_type,
    ImageToDownload,
    PixAIWebSession,
    register_local_image_names,
    _terminate_process_tree,
    _listening_pid,
    _command_line_uses_profile,
    _terminate_leftover_chrome,
    _history_scan_plan,
    PixAIError,
    AuthenticationRequired,
    main,
    save_state,
    load_state,
    _download_cookie_jar,
    download_image,
)


class PixAIDownloaderTests(unittest.TestCase):
    def test_cookie_authenticated_session_does_not_require_bearer_header(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        session._authorization = "obsolete-header"
        session._capture_session_response(Mock(
            url="https://api.pixai.art/v2/user/me", status=200,
            headers={"content-type": "application/json"}, request=Mock(headers={})))
        self.assertTrue(session._cookie_authenticated)
        self.assertIsNone(session.authorization)
        session.page = Mock()
        session.page.evaluate.return_value = {
            "status": 200, "body": {"data": [], "pageInfo": {"hasNextPage": False}}}
        with patch.object(session, "_navigate_and_capture") as navigate:
            self.assertEqual(session._fetch_task_page(None)["data"], [])
        navigate.assert_not_called()
        self.assertIsNone(session.page.evaluate.call_args.args[1]["authorization"])

    def test_only_successful_private_api_response_establishes_cookie_auth(self):
        for url, status, headers, request_headers in [
            ("https://other.example/v2/user/me", 200, {"content-type": "application/json"}, {}),
            ("https://api.pixai.art/config/constants", 200, {"content-type": "application/json"}, {}),
            ("https://api.pixai.art/v2/user/me", 401, {"content-type": "application/json"}, {}),
            ("https://api.pixai.art/v2/user/me", 200, {"content-type": "text/html"}, {}),
            ("https://api.pixai.art/v2/user/me", 200, {"content-type": "application/json"}, {"authorization": "legacy"}),
        ]:
            session = PixAIWebSession(Path("profile"), headless=True)
            session._capture_session_response(Mock(
                url=url, status=status, headers=headers, request=Mock(headers=request_headers)))
            self.assertFalse(session._cookie_authenticated)

    def test_cookie_readiness_during_navigation_does_not_wait_for_header(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        session.page = Mock()
        session.page.goto.side_effect = lambda *a, **k: session._capture_session_response(Mock(
            url="https://api.pixai.art/v2/user/me", status=200,
            headers={"content-type": "application/json"}, request=Mock(headers={})))
        session._navigate_and_capture()
        session.page.wait_for_timeout.assert_not_called()
        self.assertTrue(session._cookie_authenticated)

    def test_download_cookie_scope_respects_domain_path_and_https(self):
        jar = _download_cookie_jar([
            {"name": "session", "value": "test-only", "domain": ".pixai.art", "path": "/", "secure": True},
            {"name": "api", "value": "api-only", "domain": "api.pixai.art", "path": "/v1/media/", "secure": True},
            {"name": "refresh", "value": "not-for-media", "domain": "api.pixai.art", "path": "/v2/auth/", "secure": True},
            {"name": "unrelated", "value": "excluded", "domain": ".example.com", "path": "/"},
        ])
        image = Request("https://api.pixai.art/v1/media/id/image")
        jar.add_cookie_header(image)
        self.assertIn("session=test-only", image.get_header("Cookie"))
        self.assertIn("api=api-only", image.get_header("Cookie"))
        self.assertNotIn("refresh", image.get_header("Cookie"))
        for url in ["https://elsewhere.example/image", "http://api.pixai.art/v1/media/id/image"]:
            request = Request(url)
            jar.add_cookie_header(request)
            self.assertIsNone(request.get_header("Cookie"))

    def test_cookie_image_download_keeps_atomic_save_and_xmp(self):
        original = b"RIFF" + struct.pack("<I", 4) + b"WEBP"
        response = Mock()
        response.headers = {"Content-Type": "image/webp"}
        response.read.side_effect = [original, b""]
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        image = ImageToDownload("task", "media", 1, None, 1, "original prompt")
        with tempfile.TemporaryDirectory() as directory, patch(
            "pixai_downloader.build_opener", return_value=opener
        ):
            path = download_image(image, Path(directory), None, cookies=[
                {"name": "session", "value": "test-only", "domain": ".pixai.art", "path": "/", "secure": True}])
            self.assertEqual(path.name, "from-PixAI-task-0.webp")
            self.assertIn(b"original prompt", path.read_bytes())
            self.assertFalse(list(Path(directory).glob("*.part")))
        opener.open.assert_called_once()
        self.assertIsNone(opener.open.call_args.args[0].get_header("Authorization"))

    @staticmethod
    def rest_task(task_id="new", created_at="2026-10-24T00:00:00Z"):
        return {"id": task_id, "status": "completed", "createdAt": created_at,
                "batchSize": 4, "outputs": {"mediaIds": ["m0", None, "m2", "m3"]},
                "parameters": {"prompts": "expanded", "extra": {"naturalPrompts": "original"}}}

    def test_rest_images_preserve_indexes_and_original_prompt(self):
        images = extract_images({"data": [self.rest_task()]}, {"new": "stale cached prompt"})
        self.assertEqual([i.index for i in images], [1, 3, 4])
        self.assertEqual([i.original_prompt for i in images], ["original"] * 3)
        self.assertEqual(_filename_base(images[1]), "from-PixAI-new-2")
        self.assertEqual(images[0].batch_size, 4)

    def test_legacy_deleted_image_does_not_renumber_remaining_files(self):
        node = self.rest_task()
        node["outputs"] = {"batch": [{"mediaId": "m0", "deletedAt": "removed"}, {"mediaId": "m1"}]}
        images = extract_images({"data": {"me": {"tasks": {"edges": [{"node": node}]}}}})
        self.assertEqual([i.index for i in images], [2])

    def test_auth_capture_does_not_require_a_history_request(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        session._capture_task_request(Mock(
            url="https://api.pixai.art/graphql?operationName=getMyPreferences",
            headers={"authorization": "test-only", "x-browser-id": "browser"}))
        self.assertEqual(session.authorization, "test-only")
        self.assertIsNone(session._task_query_url)
        session._capture_task_request(Mock(url="https://other.example/graphql", headers={"authorization": "wrong"}))
        self.assertEqual(session.authorization, "test-only")

    def test_rest_pagination_reads_beyond_first_thirty(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        with patch.object(session, "_fetch_task_page", side_effect=[
            {"data": [self.rest_task("one")], "pageInfo": {"hasNextPage": True, "endCursor": "one"}},
            {"data": [self.rest_task("two", "2026-08-06T00:00:00Z")],
             "pageInfo": {"hasNextPage": True, "endCursor": "two"}},
        ]) as fetch:
            payload = session.fetch_tasks("2026-08-08")
        self.assertEqual([t["id"] for t in payload["data"]], ["one", "two"])
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [None, "one"])

    def test_repeated_history_page_is_an_error(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        page = {"data": [self.rest_task()], "pageInfo": {"hasNextPage": True, "endCursor": "same"}}
        with patch.object(session, "_fetch_task_page", return_value=page):
            with self.assertRaises(PixAIError):
                session.fetch_tasks()

    def test_rest_response_changes_and_forbidden_are_not_login_errors(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        session._authorization = "test-only"
        session.page = Mock()
        for response in [
            {"status": 200, "body": {"unexpected": []}},
            {"status": 403, "body": {}},
            {"status": 200, "body": {"data": [], "pageInfo": {}}},
            {"status": 200, "body": {"data": [{"id": "bad"}], "pageInfo": {"hasNextPage": False}}},
        ]:
            session.page.evaluate.return_value = response
            with self.assertRaises(PixAIError) as error:
                session._fetch_task_page(None)
            self.assertNotIsInstance(error.exception, AuthenticationRequired)

    def test_rest_network_error_retries_and_401_refreshes(self):
        session = PixAIWebSession(Path("profile"), headless=True)
        session._authorization = "test-only"
        session.page = Mock()
        session.page.evaluate.side_effect = [
            {"status": 503}, {"status": 401},
            {"status": 200, "body": {"data": [], "pageInfo": {"hasNextPage": False}}},
        ]
        with patch.object(session, "_navigate_and_capture") as refresh:
            self.assertEqual(session._fetch_task_page(None)["data"], [])
        refresh.assert_called_once()
        self.assertEqual(session.page.evaluate.call_count, 3)

    def test_incremental_scan_and_daily_full_reconciliation(self):
        now = datetime(2026, 10, 24, 10, tzinfo=timezone.utc)
        self.assertEqual(_history_scan_plan({}, "2026-08-07", now), ("2026-08-08", True))
        sync = {"rest_history_sync": {"after_date": "2026-08-07",
                "checked_at": (now - timedelta(minutes=10)).isoformat(),
                "full_scan_at": (now - timedelta(hours=1)).isoformat()}}
        self.assertEqual(_history_scan_plan(sync, "2026-08-07", now), ("2026-10-23", False))
        self.assertEqual(_history_scan_plan(sync, "2026-08-01", now), ("2026-08-02", True))
        sync["rest_history_sync"]["full_scan_at"] = (now - timedelta(days=1)).isoformat()
        self.assertEqual(_history_scan_plan(sync, "2026-08-07", now), ("2026-08-08", True))

    def test_failed_download_does_not_advance_history_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            sync = {"after_date": "2026-08-07", "checked_at": "2026-10-10T00:00:00+09:00",
                    "full_scan_at": "2026-10-10T00:00:00+09:00"}
            save_state(state_path, {"rest_history_sync": sync})
            with patch("pixai_downloader.PixAIWebSession") as session_class, patch(
                "pixai_downloader._download_pending", side_effect=PixAIError("download failed")
            ):
                session_class.return_value.__enter__.return_value.fetch_tasks.return_value = {
                    "data": [self.rest_task()]}
                code = main(["--once", "--after-date", "2026-08-07", "--state", str(state_path),
                             "--output", directory])
            self.assertEqual(code, 1)
            self.assertEqual(load_state(state_path)["rest_history_sync"], sync)

    def test_download_failures_are_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as directory:
            images = extract_images({"data": [self.rest_task()]})
            state = {"handled_task_masks": {}}
            with patch("pixai_downloader.download_image", side_effect=OSError("network")):
                with self.assertRaises(PixAIError):
                    _download_pending(images, state, Path(directory), Path(directory) / "state.json", None, 1)
            self.assertFalse(state["handled_task_masks"])

    def test_existing_image_index_reuses_images_but_not_prompt_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "from-PixAI-new-0.webp").write_bytes(b"image")
            (output / "old-media-m2.png").write_bytes(b"image")
            (output / "old-media-m3.webp.prompt.txt").write_bytes(b"prompt only")
            state = {"handled_task_masks": {}}
            images = extract_images({"data": [self.rest_task()]})
            with patch("pixai_downloader.download_image", return_value=output / "downloaded.webp") as download:
                result = _download_pending(images, state, output, output / "state.json", None, 1)
            self.assertEqual(result, (1, 2))
            self.assertEqual(download.call_args.args[0].media_id, "m3")
            self.assertEqual(state["handled_task_masks"]["new"], 13)

    def test_extracts_all_images_from_batch(self):
        payload = {
            "data": {
                "me": {
                    "tasks": {
                        "edges": [
                            {
                                "node": {
                                    "id": "task-1",
                                    "status": "completed",
                                    "createdAt": "2026-08-07T01:00:13.236Z",
                                    "typedParameters": {"batchSize": 4},
                                    "outputs": {
                                        "batch": [
                                            {"mediaId": "m-1"},
                                            {"mediaId": "m-2"},
                                            {"mediaId": "m-3"},
                                            {"mediaId": "m-4"},
                                            {"mediaId": "deleted", "deletedAt": "2026-08-07T01:00:00Z"},
                                        ]
                                    },
                                    "mediaId": "root-media",
                                }
                            },
                            {"node": {"id": "running", "status": "running", "mediaId": "skip"}},
                        ]
                    }
                }
            }
        }

        images = extract_images(
            payload,
            {"task-1": "original prompt from the user"},
        )

        self.assertEqual([image.media_id for image in images], ["m-1", "m-2", "m-3", "m-4"])
        self.assertEqual([image.index for image in images], [1, 2, 3, 4])
        self.assertEqual(images[0].batch_size, 4)
        self.assertEqual(images[0].original_prompt, "original prompt from the user")

    def test_falls_back_to_task_media(self):
        payload = {
            "data": {
                "me": {
                    "tasks": {
                        "edges": [
                            {
                                "node": {
                                    "id": "task-2",
                                    "status": "completed",
                                    "mediaId": "single-media",
                                }
                            }
                        ]
                    }
                }
            }
        }

        images = extract_images(payload)

        self.assertEqual([image.media_id for image in images], ["single-media"])

    def test_helpers(self):
        self.assertEqual(compact_timestamp("2026-08-07T01:00:13.236Z"), "202608070100")
        self.assertEqual(extension_from_content_type("image/webp; charset=binary"), ".webp")
        self.assertEqual(extension_from_content_type("image/jpeg"), ".jpg")
        self.assertEqual(extension_from_content_type(None), ".bin")
        self.assertEqual(created_date_in_jst("2026-08-06T15:00:00.000Z"), "2026-08-07")
        self.assertIsNone(created_date_in_jst(None))

    def test_task_request_cursor_detection(self):
        latest = "https://api.pixai.art/graphql?variables=%7B%22last%22%3A30%7D"
        older = "https://api.pixai.art/graphql?variables=%7B%22before%22%3A%22cursor%22%2C%22last%22%3A30%7D"

        self.assertFalse(_task_request_uses_cursor(latest))
        self.assertTrue(_task_request_uses_cursor(older))

    def test_task_list_operation_name(self):
        self.assertEqual(
            _task_list_operation_name(
                "https://api.pixai.art/graphql?operation=listMyTasks&operationName=listMyTasks"
            ),
            "listMyTasks",
        )
        self.assertEqual(
            _task_list_operation_name(
                "https://api.pixai.art/graphql?operation=listMyTasksTyped&operationName=listMyTasksTyped"
            ),
            "listMyTasksTyped",
        )
        self.assertIsNone(
            _task_list_operation_name(
                "https://api.pixai.art/graphql?operation=getMyInfo&operationName=getMyInfo"
            )
        )

    def test_local_filename_registration_is_compact(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            (output_dir / "from-PixAI-task-1-0.webp").write_bytes(b"image")
            (output_dir / "from-PixAI-task-1-1.webp").write_bytes(b"image")

            state = {"handled_task_masks": {}}
            registered = register_local_image_names(output_dir, state)

        self.assertEqual(registered, 2)
        self.assertEqual(state["handled_task_masks"], {"task-1": 3})

    def test_deleted_handled_image_is_not_redownloaded(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            state_path = output_dir / "state.json"
            state = {"handled_task_masks": {"task-1": 1}, "downloaded_media_ids": []}
            image = ImageToDownload(
                task_id="task-1",
                media_id="media-1",
                index=1,
                created_at="2026-08-08T00:00:00.000Z",
                batch_size=1,
            )

            result = _download_pending(
                [image], state, output_dir, state_path, None, workers=1
            )

        self.assertEqual(result, (0, 0))
        self.assertFalse(state_path.exists())

    def test_filename_matches_existing_pixai_convention(self):
        image = ImageToDownload(
            task_id="2042268253962362096",
            media_id="751978768357585696",
            index=1,
            created_at="2026-08-07T00:55:12.315Z",
            batch_size=4,
        )

        self.assertEqual(_filename_base(image), "from-PixAI-2042268253962362096-0")

    def test_filters_completed_tasks_by_jst_date(self):
        payload = {
            "data": {
                "me": {
                    "tasks": {
                        "edges": [
                            {
                                "node": {
                                    "id": "target",
                                    "status": "completed",
                                    "createdAt": "2026-08-06T15:00:00.000Z",
                                }
                            },
                            {
                                "node": {
                                    "id": "other-day",
                                    "status": "completed",
                                    "createdAt": "2026-08-06T14:59:59.000Z",
                                }
                            },
                            {
                                "node": {
                                    "id": "unfinished",
                                    "status": "running",
                                    "createdAt": "2026-08-06T15:00:00.000Z",
                                }
                            },
                        ]
                    }
                }
            }
        }

        self.assertEqual(completed_task_ids_for_date(payload, "2026-08-07"), ["target"])

    def test_filters_completed_tasks_after_jst_date(self):
        payload = {
            "data": {
                "me": {
                    "tasks": {
                        "edges": [
                            {
                                "node": {
                                    "id": "before-cutoff",
                                    "status": "completed",
                                    "createdAt": "2026-08-07T14:59:59.000Z",
                                }
                            },
                            {
                                "node": {
                                    "id": "after-cutoff",
                                    "status": "completed",
                                    "createdAt": "2026-08-07T15:00:00.000Z",
                                }
                            },
                        ]
                    }
                }
            }
        }

        self.assertEqual(
            completed_task_ids_after_date(payload, "2026-08-07"),
            ["after-cutoff"],
        )

    def test_original_prompt_prefers_natural_prompt(self):
        parameters = {
            "prompts": "prompt-helper result",
            "extra": {"naturalPrompts": "user's original prompt"},
        }

        self.assertEqual(
            _original_prompt_from_parameters(parameters),
            "user's original prompt",
        )

    def test_embeds_xmp_in_webp_without_reencoding(self):
        original = b"RIFF" + struct.pack("<I", 4) + b"WEBP"
        xmp = b"<x:xmpmeta>original prompt</x:xmpmeta>"

        updated = embed_xmp_bytes(original, xmp)

        self.assertIsNotNone(updated)
        self.assertIn(b"XMP ", updated)
        self.assertIn(xmp, updated)
        self.assertEqual(struct.unpack("<I", updated[4:8])[0], len(updated) - 8)

    def test_terminates_only_the_owned_process_tree(self):
        process = Mock()
        process.pid = 4321
        process.poll.return_value = None
        process.wait.return_value = 0

        with patch(
            "pixai_downloader.subprocess.run",
            return_value=subprocess.CompletedProcess(["taskkill"], 0),
        ) as run:
            self.assertTrue(
                _terminate_process_tree(
                    process,
                    reason="test",
                )
            )

        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            ["taskkill", "/PID", "4321", "/T", "/F"],
        )
        process.wait.assert_called_once_with(timeout=15)

    def test_listening_pid_parses_netstat_output(self):
        netstat = (
            "  TCP    127.0.0.1:9222         0.0.0.0:0              LISTENING       7088\n"
            "  TCP    127.0.0.1:9222         127.0.0.1:51000        ESTABLISHED     7088\n"
            "  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1234\n"
        )
        with patch(
            "pixai_downloader.subprocess.run",
            return_value=subprocess.CompletedProcess(["netstat"], 0, stdout=netstat),
        ):
            self.assertEqual(_listening_pid(9222), 7088)
            self.assertIsNone(_listening_pid(9223))

    def test_command_line_uses_profile_matching(self):
        profile = Path("C:/Users/test/Projects/pixai/.pixai-chrome-profile")
        good = (
            '"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" '
            "--remote-debugging-port=9222 "
            "--user-data-dir=C:\\Users\\test\\Projects\\pixai\\.pixai-chrome-profile "
            "--headless=new"
        )
        self.assertTrue(_command_line_uses_profile(good, profile))
        other = good.replace(".pixai-chrome-profile", "Default")
        self.assertFalse(_command_line_uses_profile(other, profile))
        self.assertFalse(_command_line_uses_profile(None, profile))
        self.assertFalse(_command_line_uses_profile("", profile))

    def test_terminate_leftover_chrome_kills_verified_profile(self):
        profile = Path("C:/Users/test/Projects/pixai/.pixai-chrome-profile")
        command_line = "chrome.exe --user-data-dir=" + str(profile) + " --headless=new"
        with patch("pixai_downloader._listening_pid", return_value=7088), patch(
            "pixai_downloader._process_command_line", return_value=command_line
        ), patch(
            "pixai_downloader.subprocess.run",
            return_value=subprocess.CompletedProcess(["taskkill"], 0),
        ) as run, patch("pixai_downloader._cdp_version", return_value=None):
            self.assertTrue(
                _terminate_leftover_chrome(9222, profile, reason="test")
            )
        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            ["taskkill", "/PID", "7088", "/T", "/F"],
        )

    def test_terminate_leftover_chrome_refuses_unverified_process(self):
        profile = Path("C:/Users/test/Projects/pixai/.pixai-chrome-profile")
        command_line = "chrome.exe --user-data-dir=C:\\Users\\test\\Other --headless=new"
        with patch("pixai_downloader._listening_pid", return_value=7088), patch(
            "pixai_downloader._process_command_line", return_value=command_line
        ), patch("pixai_downloader.subprocess.run") as run:
            self.assertFalse(
                _terminate_leftover_chrome(9222, profile, reason="test")
            )
        run.assert_not_called()

    def test_terminate_leftover_chrome_without_listening_pid(self):
        with patch("pixai_downloader._listening_pid", return_value=None), patch(
            "pixai_downloader.subprocess.run"
        ) as run:
            self.assertFalse(
                _terminate_leftover_chrome(9222, Path("profile"), reason="test")
            )
        run.assert_not_called()

    def test_existing_cdp_connection_is_not_terminated(self):
        session = PixAIWebSession(Path(".pixai-chrome-profile"), headless=True)
        playwright = Mock()
        session._playwright = playwright

        with patch("pixai_downloader._terminate_process_tree") as terminate:
            session.__exit__(None, None, None)

        terminate.assert_not_called()
        playwright.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()

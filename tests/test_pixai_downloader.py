import struct
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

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
)


class PixAIDownloaderTests(unittest.TestCase):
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

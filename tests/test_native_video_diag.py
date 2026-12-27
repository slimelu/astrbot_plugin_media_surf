"""Offline native video diagnostics and fallback contracts."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx

from astrbot_plugin_media_surf.media import native_video as nv


class Diagnostics(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, payload, stage="responses", status=200, expected=""):
        event = SimpleNamespace(_native_instruction="inspect")
        config = SimpleNamespace(enable_native_video_api=True, native_video_model="test",
                                 native_video_daily_limit=0, native_video_max_sec=60,
                                 native_video_max_mb=10, native_video_max_output_tokens=0)
        client = MagicMock()
        request = httpx.Request("POST", "https://example.invalid/?sig=sk-testsecret")
        result = payload if isinstance(payload, Exception) else httpx.Response(status, json=payload, request=request)
        upload = httpx.Response(200, json={"id": "file"}, request=request)
        client.post.side_effect = [result] if stage == "upload" else [upload, result]
        client.delete.return_value = httpx.Response(200, json={"deleted": True}, request=request)
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            nv, requested=lambda *args: True, AckSession=MagicMock(), record_usage=MagicMock(),
            prepare_video=lambda path, *args, **kwargs: path, credentials=lambda config: ("fake", None),
        ), patch.object(nv.httpx, "Client") as factory, patch.object(nv, "logger") as logger:
            factory.return_value.__enter__.return_value = client
            path = Path(folder) / "sample.mp4"
            path.write_bytes(b"stub")
            self.assertEqual(await nv.inspect(event, config, path), expected)
            self.assertTrue(event._native_claimed)
            self.assertEqual(client.delete.call_count, int(stage != "upload"))
            self.assertEqual(client.post.call_count, 1 if stage == "upload" else 2)
            logs = str(logger.warning.call_args_list)
            self.assertNotIn("sk-testsecret", logs)
            self.assertNotIn("Bearer", logs)
            if expected:
                self.assertEqual(event._native_notice, "")
                logger.warning.assert_not_called()
            else:
                reason = "原生视频精看超时" if isinstance(payload, httpx.TimeoutException) else "原生视频精看失败，请检查提供商配置或视频格式"
                self.assertEqual(event._native_notice, reason + "，已回退到常规音画解析。")
                self.assertIn("elapsed_s=", logs)
            return logs

    async def test_http(self):
        for stage, status in (("upload", 413), ("responses", 503)):
            logs = await self.run_case({"error": {"message": "Bearer sk-testsecret", "code": "sk-testsecret",
                                                  "type": "invalid_request_error"}}, stage, status)
            for field in (f"stage={stage}", f"status_code={status}", "exc_type=HTTPStatusError",
                          "error_code=invalid_request_error"):
                self.assertIn(field, logs)

    async def test_transport(self):
        for stage, error in (("upload", httpx.ConnectError), ("responses", httpx.ReadTimeout)):
            logs = await self.run_case(error("Bearer sk-testsecret"), stage)
            self.assertIn(f"stage={stage}", logs)
            self.assertIn(f"exc_type={error.__name__}", logs)

    async def test_validate(self):
        call = {"type": "video_read_call"}
        message = {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}
        for status, items, reason, read, length in (
            ("incomplete", [message], "status_not_completed", False, 2),
            ("completed", [message, {"type": "sk-testsecret"}], "missing_video_read", False, 2),
            ("completed", [call], "empty_answer", True, 0),
            ("completed", [call, {"type": "video_read_call_output"}], "empty_video_output", True, 0),
        ):
            logs = await self.run_case(dict(status=status, output=items,
                                            incomplete_details={"reason": "max_output_tokens"}))
            for field in ("stage=validate", f"reason={reason}", f"response_status={status}",
                          "incomplete_reason=max_output_tokens", "output_types=", f"has_video_read={read}",
                          f"answer_len={length}"):
                self.assertIn(field, logs)
        await self.run_case(dict(status="completed", output=[call, message]), expected="ok")

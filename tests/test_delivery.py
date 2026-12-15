import base64
import contextlib
import http.client
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from test_imagegen import FakeBinaryResponse, FakeJsonResponse, picture

import imagegen as app
import image_transport as transport


def inline(data):
    return {"b64_json": base64.b64encode(data).decode("ascii")}


def response(*images):
    return FakeJsonResponse({"data": [inline(data) for data in images]})


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.chdir(self.root))
        self.api = self.enterContext(patch.object(transport, "open_api"))
        self.download = self.enterContext(patch.object(transport, "open_download"))
        self.config = self.enterContext(patch.object(app, "ensure_config", return_value=app.Config(
            "dummy", "https://api.example.test/v1", "example"
        )))

    def cli(self, *args, expected=0):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = app.main(list(args))
        self.assertEqual(status, expected, err.getvalue())
        label, value = out.getvalue().strip().split("=", 1)
        result = json.loads(value)
        if expected:
            self.assertEqual(label, "DIAGNOSTIC_REPORT")
            return Path(result).read_text(encoding="utf-8")
        self.assertEqual(label, "IMAGE_PATHS" if isinstance(result, list) else "IMAGE_PATH")
        return result

    def test_reject_text_and_corrupt_images(self):
        for invalid in [b"text", picture()[:8], picture()[:-1], picture("JPEG")[:-40], picture("WEBP")[:-8]]:
            with self.subTest(size=len(invalid)):
                self.api.return_value = response(invalid)
                report = self.cli("demo", expected=1)
                self.assertIn("invalid_image_payload", report)

    def test_invalid_edit_input_never_submitted(self):
        source = self.root / "source.png"
        source.write_bytes(picture()[:8])
        report = self.cli("demo", "--image", str(source), expected=1)
        self.assertIn("invalid_image_input", report)
        self.api.assert_not_called()

    def test_empty_edit_does_not_generate(self):
        with self.assertRaises(app.ImagegenError):
            app.edit_image(self.config.return_value, "demo", "1024x1024", [], self.root / "test.png")
        self.api.assert_not_called()

    def test_html_download_fails_at_download(self):
        self.api.return_value = FakeJsonResponse({"data": [{"url": "https://example.test/cdn"}]})
        self.download.return_value = FakeBinaryResponse(b"<html>error</html>")
        report = self.cli("demo", expected=1)
        self.assertIn("图片下载", report)
        self.assertIn("invalid_image_payload", report)

    def test_download_401_is_not_key_failure(self):
        self.download.side_effect = urllib.error.HTTPError("https://example.test", 401, "", {}, io.BytesIO())
        with self.assertRaises(app.ImagegenError) as ctx:
            app._download_image("https://example.test/image")
        self.assertEqual(ctx.exception.code, "download_unauthorized")
        self.assertNotIn("API Key", str(ctx.exception))

    def test_invalid_batch_never_published(self):
        self.api.return_value = response(picture(), b"invalid")
        self.cli("demo", "--delivery", "all", expected=1)
        self.assertFalse(list(self.root.rglob("*.png")))

    def test_preserve_actual_formats_and_privacy(self):
        files = [picture(fmt) for fmt in ("PNG", "JPEG", "WEBP")]
        self.api.return_value = response(*files)
        paths = self.cli("Example private launch", "--delivery", "all")
        self.assertEqual([Path(p).suffix for p in paths], [".png", ".jpg", ".webp"])
        self.assertEqual([Path(p).read_bytes() for p in paths], files)
        self.assertNotIn("private", Path(paths[0]).name)

    def test_preflight_rejects_conflict_and_unwritable_parent(self):
        Path("taken.png").write_bytes(b"keep")
        for name in ("taken.png", "taken.png/second.png", "out.txt"):
            report = self.cli("demo", "--output", name, expected=1)
            self.assertIn("输出预检", report)
        self.api.assert_not_called()
        self.assertEqual(Path("taken.png").read_bytes(), b"keep")

    def test_recovery_after_second_write_fails_is_offline(self):
        originals = [picture(), picture("JPEG")]
        self.api.return_value = response(*originals)
        self.api.return_value.headers = {"x-request-id": "req_42"}
        write = app._write_new_file_atomically

        def fail_second(target, data):
            if target.suffix == ".jpg":
                raise app.ImagegenError("disk full", phase="local_write")
            write(target, data)

        with patch.object(app, "_write_new_file_atomically", side_effect=fail_second):
            report = self.cli("demo", "--delivery", "all", "--output", "batch.png", expected=1)
        self.assertIn("req_42", report)
        self.assertFalse(Path("batch-1.png").exists())
        job = report.split("--recover ")[1].split()[0]
        paths = self.cli("--recover", job)
        self.assertEqual([Path(p).read_bytes() for p in paths], originals)
        (self.root / "outputs" / "recovery" / job / "0.bin").write_bytes(picture("JPEG"))
        self.assertIn("recovery_invalid", self.cli("--recover", job, expected=1))
        self.assertIn("recovery_invalid", self.cli("--recover", "../bad", expected=1))
        self.api.assert_called_once()
        self.config.assert_called_once()
        self.download.assert_not_called()

    def test_incomplete_response_and_disconnect(self):
        self.api.side_effect = http.client.RemoteDisconnected()
        report = self.cli("test", expected=1)
        self.assertIn("connection_interrupted", report)
        self.assertIn("结果状态：不确定", report)
        self.api.side_effect = None
        raw = response(picture())
        raw.headers = {"Content-Length": "10000", "x-request-id": "bad\nheader"}
        self.api.return_value = raw
        report = self.cli("test", expected=1)
        self.assertIn("response_incomplete", report)
        self.assertNotIn("bad", report)
        self.assertEqual(self.api.call_count, 2)

    def test_content_length_above_budget_stops_before_reading(self):
        raw = FakeBinaryResponse(b"ignored")
        raw.headers = {"Content-Length": str(app.MAX_JSON_RESPONSE_BYTES + 1)}
        self.api.return_value = raw
        with patch.object(raw, "read") as read:
            self.assertIn("response_body_too_large", self.cli("test", expected=1))
        read.assert_not_called()

    def test_validate_pixel_budget(self):
        self.api.return_value = response(picture())
        with patch.object(app.image_checks, "MAX_PIXELS", 100):
            with self.assertRaises(app.ImagegenError) as result:
                app.generate_image(self.config.return_value, "test", "1024x1024", Path("target.png"))
        self.assertEqual(result.exception.code, "invalid_image_payload")

    def test_recovery_on_changed_extension_conflict(self):
        Path("taken.jpg").write_bytes(b"old")
        self.api.return_value = response(picture("JPEG"))
        report = self.cli("demo", "--output", "taken.png", expected=1)
        self.assertIn("output_already_exists", report)
        self.assertEqual(Path("taken.jpg").read_bytes(), b"old")
        job = report.split("--recover ")[1].split()[0]
        self.assertEqual(Path(self.cli("--recover", job)).read_bytes(), picture("JPEG"))
        self.api.assert_called_once()

    def test_capabilities_offline(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(app.main(["--capabilities"]), 0)
        self.assertEqual(json.loads(stdout.getvalue())["version"], app.VERSION)
        self.api.assert_not_called()
        self.config.assert_not_called()

    def test_large_inline_batch(self):
        # Valid 4 MiB PNGs without compression.
        from PIL import Image
        data = io.BytesIO()
        Image.new("RGB", (1200, 1200)).save(data, "PNG", compress_level=0)
        self.api.return_value = response(*([data.getvalue()] * 4))
        self.assertGreater(len(self.api.return_value._body), 20 * 1024 * 1024)
        self.assertEqual(len(self.cli("demo", "--delivery", "all")), 4)
        self.assertTrue(Path(self.cli("demo")).is_file())

    def test_reject_oversize_and_missing_decoder_before_submit(self):
        for size in ("10x10", "99999x99999"):
            self.assertIn("unsupported_image_size", self.cli("demo", "--size", size, expected=1))
        with patch.object(app.image_checks, "require_decoder", side_effect=RuntimeError("missing")):
            self.assertIn("decoder_missing", self.cli("demo", expected=1))
        self.api.assert_not_called()

    def test_stdin_and_exclusive_modes(self):
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO("城市".encode()))):
            self.api.return_value = response(picture())
            self.cli("--prompt-stdin")
        self.assertEqual(json.loads(self.api.call_args.args[0].data)["prompt"], "城市")
        for args in [("--recover", "abc", "prompt"), ("--diagnose", "--size", "1024x1024"),
                     ("--capabilities", "--configure")]:
            self.cli(*args, expected=1)
        self.api.assert_called_once()


class TransportTests(unittest.TestCase):
    def test_reject_untrusted_downloads_and_redirects(self):
        request = urllib.request.Request("https://cdn.example.test/file")
        for url in ["http://example.test/file", "https://a@b/", "https://example.test:8080"]:
            with self.assertRaises(transport.UnsafeDownload):
                transport.open_download(urllib.request.Request(url), timeout=2)
            with patch("urllib.request.OpenerDirector.open") as send:
                send.side_effect = urllib.error.HTTPError(request.full_url, 302, "", {"Location": url}, io.BytesIO())
                with self.assertRaises(transport.UnsafeDownload):
                    transport.open_download(request, timeout=2)
                send.assert_called_once()
        self.assertIsNone(transport._NoRedirect().redirect_request(request, None, 302, "", {}, "https://elsewhere.test"))

    def test_redirect_does_not_drain_body_or_forward_credentials(self):
        request = urllib.request.Request("https://example.test/a", headers={"Authorization": "dummy"})
        body = io.BytesIO(b"unused")
        redirect = urllib.error.HTTPError(request.full_url, 302, "", {"Location": "/b"}, body)
        with patch.object(body, "read") as read, patch("urllib.request.OpenerDirector.open") as send:
            send.side_effect = [redirect, "ok"]
            self.assertEqual(transport.open_download(request, timeout=2), "ok")
            read.assert_not_called()
            self.assertTrue(body.closed)
            self.assertFalse(send.call_args.args[0].has_header("Authorization"))

    def test_private_dns_is_blocked_before_connect(self):
        address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
        with patch.object(socket, "getaddrinfo", return_value=[address]), patch.object(socket, "socket") as connect:
            with self.assertRaises(transport.UnsafeDownload):
                transport.open_download(urllib.request.Request("https://example.test/file"), timeout=2)
            connect.assert_not_called()

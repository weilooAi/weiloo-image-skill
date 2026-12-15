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


class GenerationOptionsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.chdir(self.root))
        self.api = self.enterContext(patch.object(transport, "open_api"))
        self.config = self.enterContext(patch.object(app, "ensure_config", return_value=app.Config(
            "test-token", app.DEFAULT_BASE_URL, app.DEFAULT_MODEL
        )))

    def invoke(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(app.main(list(args)), expected, err.getvalue())
        self.stderr = err.getvalue()
        self.assertNotIn("test-token", out.getvalue())
        self.assertNotIn("private-prompt", out.getvalue())
        return {tag: json.loads(value) for tag, value in
                (line.split("=", 1) for line in out.getvalue().splitlines())}

    def test_passive_all_checks_base_target_before_request(self):
        Path("taken.png").write_bytes(b"old")
        self.invoke("demo", "--delivery", "all", "--output", "taken.png", expected=1)
        self.api.assert_not_called()

    def test_exact_size_reserved_files_checked_before_submission(self):
        for name in ("avatar-original.png", "pair-1-original.png", "pair-2.png"):
            with self.subTest(name=name):
                path = Path(name)
                path.write_bytes(b"preserve")
                args = ["--count", "2", "-o", "pair.png"] if name.startswith("pair") else ["-o", "avatar.png"]
                result = self.invoke("demo", "--exact-size", "512x512", *args, expected=1)
                report = Path(result["DIAGNOSTIC_REPORT"]).read_text(encoding="utf8")
                self.assertIn("output_already_exists", report)
                self.assertEqual(path.read_bytes(), b"preserve")
                path.unlink()
        self.api.assert_not_called()

    def test_exact_size_same_extension_keeps_original_and_output_separate(self):
        from PIL import Image
        self.api.return_value = response(picture())
        out = self.invoke("demo", "--exact-size", "100x100", "--metadata")
        item = out["IMAGE_METADATA"]["images"][0]
        self.assertNotEqual(item["original_path"], item["path"])
        self.assertTrue(Path(item["original_path"]).exists())
        with Image.open(item["path"]) as image:
            self.assertEqual(image.size, (100, 100))

    def test_metadata_matches_canonical_path_with_parent_reference(self):
        Path("subdir").mkdir()
        self.api.return_value = response(picture())
        out = self.invoke("demo", "--output", "subdir/../test.png", "--metadata")
        item = out["IMAGE_METADATA"]["images"][0]
        self.assertEqual(item["original_path"], out["IMAGE_PATH"])
        self.assertEqual(item["path"], out["IMAGE_PATH"])

    def test_pair_single_post_metadata_and_order(self):
        files = [picture("JPEG"), picture("WEBP")]
        self.api.return_value = response(*files)
        self.api.return_value.headers = {"x-request-id": "req_42"}
        out = self.invoke("private-prompt", "--count", "2", "--aspect-ratio", "3:2", "--metadata")
        self.api.assert_called_once()
        body = json.loads(self.api.call_args.args[0].data)
        self.assertEqual((body["n"], body["size"]), (2, "1536x1024"))
        self.assertEqual([Path(p).read_bytes() for p in out["IMAGE_PATHS"]], files)
        meta = out["IMAGE_METADATA"]
        self.assertEqual(meta["request_id"], "req_42")
        self.assertEqual([meta[k] for k in ("requested_count", "returned_count", "delivered_count")], [2, 2, 2])
        self.assertEqual([im["format"] for im in meta["images"]], ["JPEG", "WEBP"])

    def test_pair_shortfall_keeps_result_and_warns(self):
        self.api.return_value = response(picture())
        out = self.invoke("demo", "--count", "2")
        self.assertEqual(len(out["IMAGE_PATHS"]), 1)
        self.assertIn("实际返回 1 张", self.stderr)
        self.api.assert_called_once()

    def test_ratio_and_passive_delivery_never_set_count(self):
        for ratio, size in [("1:1", "1024x1024"), ("3:2", "1536x1024"), ("2:3", "1024x1536")]:
            self.api.return_value = response(picture())
            self.invoke("demo", "--aspect-ratio", ratio, "--delivery", "all")
            body = json.loads(self.api.call_args.args[0].data)
            self.assertEqual(body["size"], size)
            self.assertNotIn("n", body)

    def test_edit_with_local_resize_and_transparent_padding(self):
        from PIL import Image
        path = self.root / "source.png"
        path.write_bytes(picture())
        original = picture("JPEG")
        self.api.return_value = response(original)
        out = self.invoke("demo", "--image", str(path), "--exact-size", "100x150", "--metadata")
        req = self.api.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/edits"))
        self.assertIn(b"1024x1536", req.data)
        self.assertNotIn(b'name="n"', req.data)
        item = out["IMAGE_METADATA"]["images"][0]
        self.assertEqual(Path(item["original_path"]).read_bytes(), original)
        self.assertEqual(item["actual_size"], "20x12")
        self.assertEqual(item["output_size"], "100x150")
        self.assertEqual(item["path"], out["IMAGE_PATH"])
        with Image.open(item["path"]) as image:
            self.assertEqual(image.size, (100, 150))
            self.assertEqual(image.getbbox(), (0, 45, 100, 105))

    def test_matching_exact_size_preserves_bytes_without_duplicate(self):
        from PIL import Image
        b = io.BytesIO()
        Image.new("RGB", (100, 100)).save(b, "JPEG")
        self.api.return_value = response(b.getvalue())
        out = self.invoke("demo", "--size", "1024x1024", "--exact-size", "100x100", "--metadata")
        item = out["IMAGE_METADATA"]["images"][0]
        self.assertEqual(item["original_path"], out["IMAGE_PATH"])
        self.assertFalse(item["resized"])
        self.assertEqual(Path(item["path"]).read_bytes(), b.getvalue())

    def test_export_rollback_and_offline_recovery(self):
        originals = [picture(), picture("JPEG")]
        self.api.return_value = response(*originals)
        write = app._write_new_file_atomically
        def fail_last(path, data):
            if path.name == "pair-2.png":
                raise app.ImagegenError("write failure", phase="local_write")
            write(path, data)
        with patch.object(app, "_write_new_file_atomically", side_effect=fail_last):
            error = self.invoke("demo", "--count", "2", "--exact-size", "150x100",
                                "--output", "pair.png", expected=1)
        self.assertFalse(list(self.root.glob("pair*")))
        job = Path(error["DIAGNOSTIC_REPORT"]).read_text(encoding="utf8").split("--recover ")[1].split()[0]
        restored = self.invoke("--recover", job, "--exact-size", "150x100", "--metadata")
        self.api.assert_called_once()
        self.config.assert_called_once()
        self.assertEqual([Path(i["original_path"]).read_bytes()
                          for i in restored["IMAGE_METADATA"]["images"]], originals)
        self.assertEqual(len(restored["IMAGE_PATHS"]), 2)

    def test_unverified_provider_rejected_before_request(self):
        self.config.return_value = app.Config("test-token", "https://example.test", app.DEFAULT_MODEL)
        self.invoke("demo", "--count", "2", expected=1)
        self.invoke("demo", "--aspect-ratio", "3:2", expected=1)
        self.api.assert_not_called()

    def test_options_rejected_without_network(self):
        Path("pair-2.png").write_bytes(b"existing")
        for args in [
            ["--image", "input.png", "--count", "2"], ["--count", "3"],
            ["--count", "2", "--delivery", "first"], ["--exact-size", "99999x99999"],
            ["--aspect-ratio", "16:9"], ["--aspect-ratio", "1:1", "--size", "1024x1024"],
            ["--count", "2", "-o", "pair.png"],
        ]:
            self.invoke("demo", *args, expected=1)
        self.invoke("--diagnose", "--metadata", expected=1)
        self.invoke("--recover", "job", "--count", "2", expected=1)
        self.api.assert_not_called()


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

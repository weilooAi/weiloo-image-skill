#!/usr/bin/env python3
"""Generate and edit images through Weiloo's OpenAI-compatible Images API."""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import socket
import http.client
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Final
import urllib.error
import urllib.parse
import urllib.request


if __package__:
    from . import image_checks, image_recovery, image_transport
else:
    import image_checks
    import image_recovery
    import image_transport


SCRIPT_DIR: Final = Path(__file__).resolve().parent
DEFAULT_BASE_URL: Final = "https://ai.weiloo.com/v1"
DEFAULT_MODEL: Final = "gpt-image-2.5"
DEFAULT_SIZE: Final = "1024x1024"
VERSION: Final = "1.2.0"
ASPECT_RATIOS: Final = {"1:1": DEFAULT_SIZE, "3:2": "1536x1024", "2:3": "1024x1536"}
USER_AGENT: Final = f"Codex-Weiloo-Image-Skill/{VERSION}"
IMAGE_REQUEST_TIMEOUT_SECONDS: Final = 5 * 60
IMAGE_DOWNLOAD_TIMEOUT_SECONDS: Final = 120
DIAGNOSTIC_TIMEOUT_SECONDS: Final = 30
MAX_IMAGE_BYTES: Final = 50 * 1024 * 1024
MAX_DELIVERY_IMAGES: Final = 4
MAX_DELIVERY_TOTAL_BYTES: Final = 80 * 1024 * 1024
# Four padded Base64 strings plus JSON metadata and whitespace.
MAX_JSON_RESPONSE_BYTES: Final = 4 * ((MAX_DELIVERY_TOTAL_BYTES + 2) // 3) + 2 * 1024 * 1024
MAX_EDIT_IMAGES: Final = 4
MAX_EDIT_IMAGE_BYTES: Final = 20 * 1024 * 1024
MAX_EDIT_TOTAL_BYTES: Final = 40 * 1024 * 1024
SIZE_PATTERN: Final = re.compile(r"^[1-9][0-9]{1,4}x[1-9][0-9]{1,4}$")
PHASE_LABELS: Final = {
    "configuration": "配置读取",
    "input": "输入校验",
    "image_input": "图片输入校验",
    "generation_request": "图片生成请求",
    "generation_response": "图片生成响应",
    "edit_request": "图片编辑请求",
    "edit_response": "图片编辑响应",
    "image_download": "图片下载",
    "output_check": "输出预检",
    "recovery": "本地恢复",
    "local_write": "本地写入",
    "unknown": "未知阶段",
}


class ImagegenError(Exception):
    """An expected failure that is safe to show to a non-technical user."""

    def __init__(
        self,
        message: str,
        *,
        phase: str = "unknown",
        code: str = "unclassified",
        status_code: int | None = None,
        response_mode: str | None = None,
        remote_host: str | None = None,
        outcome_uncertain: bool = False,
    ) -> None:
        super().__init__(message)
        self.phase = phase
        defaults = {
            "configuration": "configuration_invalid",
            "input": "invalid_arguments",
            "image_input": "invalid_image_input",
            "generation_response": "invalid_response",
            "edit_response": "invalid_response",
            "local_write": "local_write_failed",
            "recovery": "recovery_invalid",
            "output_check": "output_not_writable",
        }
        self.code = defaults.get(phase, code) if code == "unclassified" else code
        self.request_id: str | None = None
        self.recovery_id: str | None = None
        self.status_code = status_code
        self.response_mode = response_mode
        self.remote_host = remote_host
        self.outcome_uncertain = outcome_uncertain


class ConfigurationRequiredError(ImagegenError):
    """Raised when the saved API Key is absent or empty."""

    def __init__(self, message: str, *, phase: str = "configuration") -> None:
        super().__init__(message, phase=phase, code="configuration_missing")


@dataclass(frozen=True)
class Config:
    api_key: str
    base_url: str
    model: str


@dataclass(frozen=True)
class ModelProbe:
    """A redacted result from the optional, non-image diagnostic request."""

    endpoint_status: str
    model_status: str


@dataclass(frozen=True)
class EditImage:
    """A validated image that is safe to include in an edit multipart request."""

    filename: str
    content_type: str
    content: bytes


class FriendlyArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ImagegenError("参数不正确，请查看 --help。", phase="input")


def default_config_path() -> Path:
    return Path.home() / ".codex" / "weiloo-image" / "config.json"


def _normalize_base_url(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ImagegenError("配置中的 API 地址无效，请重新配置。", phase="configuration")
    base_url = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlparse(base_url)
        _ = parsed.port
    except ValueError as exc:
        raise ImagegenError("配置中的 API 地址无效。", phase="configuration") from exc
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
        raise ImagegenError("请使用有效的 HTTPS 图片接口地址。", phase="configuration")
    return base_url


def _normalized_string(value: object, default: str, field_name: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise ImagegenError(f"配置中的 {field_name} 无效，请重新配置。", phase="configuration")
    return value.strip()


def load_config(config_path: Path | None = None) -> Config:
    """Load the user configuration, falling back only for optional defaults."""
    location = config_path or default_config_path()
    if not location.is_file():
        raise ConfigurationRequiredError("未找到 API Key。", phase="configuration")

    try:
        raw = json.loads(location.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ImagegenError("配置文件无法读取，请重新配置。", phase="configuration") from exc

    if not isinstance(raw, dict):
        raise ImagegenError("配置文件格式错误，请重新配置。", phase="configuration")

    api_key = raw.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        raise ConfigurationRequiredError("未找到 API Key。", phase="configuration")

    return Config(
        api_key=api_key.strip(),
        base_url=_normalize_base_url(raw.get("base_url", DEFAULT_BASE_URL)),
        model=_normalized_string(raw.get("model"), DEFAULT_MODEL, "模型"),
    )


def _run_setup(first_use: bool = False) -> None:
    """Invoke the bundled setup flow without putting a secret on the command line."""
    if first_use:
        print("未检测到 API Key。")
    setup_script = SCRIPT_DIR / "setup.py"
    try:
        completed = subprocess.run([sys.executable, str(setup_script)], check=False)
    except OSError as exc:
        raise ImagegenError("无法启动配置流程，请重新尝试。", phase="configuration") from exc

    if completed.returncode != 0:
        raise ConfigurationRequiredError(
            "没有 API Key。请重新输入 API Key 后重试。",
            phase="configuration",
        )


def ensure_config() -> Config:
    """Load saved credentials or launch first-use setup automatically."""
    try:
        return load_config()
    except ConfigurationRequiredError:
        _run_setup(first_use=True)
        return load_config()


def friendly_error(status_code: int | None) -> str:
    """Map transport failures to the short messages promised to users."""
    if status_code == 401:
        return "API Key 无效，请检查。"
    if status_code == 403:
        return "图片服务拒绝该请求，请检查账户权限或稍后重试。"
    if status_code == 429:
        return "API 请求次数达到限制。"
    if status_code == 504:
        return "图片服务响应超时，请稍后重试。"
    if status_code is None:
        return "无法连接图片服务，请检查网络。"
    return f"图片生成失败（服务返回 {status_code}）。请稍后再试。"


def _image_request_error(status_code: int) -> str:
    """Explain gateway timeouts without mistaking them for local timeouts."""
    if status_code == 504:
        return (
            "图片服务网关超时。服务端可能仍在生成或已完成，"
            "请先在服务后台确认结果；不要立即重试。"
        )
    if status_code >= 500:
        return f"图片服务返回 HTTP {status_code}，请先确认后台结果。"
    if 300 <= status_code < 400:
        return "图片接口发生重定向，已停止请求。请核对服务地址。"
    return friendly_error(status_code)


def _is_timeout_error(error: BaseException) -> bool:
    if isinstance(error, (TimeoutError, socket.timeout)):
        return True
    return isinstance(error, urllib.error.URLError) and isinstance(
        error.reason,
        (TimeoutError, socket.timeout),
    )


def _local_request_timeout_message() -> str:
    return (
        f"本地等待图片服务超过 {IMAGE_REQUEST_TIMEOUT_SECONDS // 60} 分钟。"
        "服务端结果可能仍在处理中，请先在服务后台确认；不要立即重试。"
    )


def validate_size(value: str) -> str:
    size = value.strip()
    if not SIZE_PATTERN.fullmatch(size):
        raise ImagegenError("图片尺寸格式应为 1024x1024。", phase="input")
    width, height = map(int, size.split("x"))
    if min(width, height) < 64 or width * height > image_checks.MAX_PIXELS:
        raise ImagegenError("请求尺寸每边至少 64 像素，最多 4000 万像素。", phase="input", code="unsupported_image_size")
    return size


def _dimensions(size: str) -> tuple[int, int]:
    width, height = size.split("x")
    return int(width), int(height)


def _request_size(config: Config, size: str | None, ratio: str | None, exact: str | None) -> str:
    if size:
        return size
    if (config.base_url, config.model) != (DEFAULT_BASE_URL, DEFAULT_MODEL):
        if ratio:
            raise ImagegenError("自定义接口或模型请直接指定 --size。", phase="input")
        return DEFAULT_SIZE
    if ratio:
        return ASPECT_RATIOS[ratio]
    if exact:
        width, height = _dimensions(exact)
        if width * 2 == height * 3:
            return ASPECT_RATIOS["3:2"]
        if width * 3 == height * 2:
            return ASPECT_RATIOS["2:3"]
    return DEFAULT_SIZE


def build_generation_request(config: Config, prompt: str, size: str, *, count: int = 1) -> urllib.request.Request:
    payload = {
        "model": config.model,
        "prompt": prompt,
        "size": size,
    }
    if count == 2 and (config.base_url, config.model) == (DEFAULT_BASE_URL, DEFAULT_MODEL):
        payload["n"] = count
    elif count != 1:
        raise ImagegenError("指定两张仅支持默认 Weiloo 接口与模型的文生图。", phase="input")
    return urllib.request.Request(
        f"{config.base_url}/images/generations",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )


def _require_decoder() -> None:
    try:
        image_checks.require_decoder()
    except RuntimeError as exc:
        raise ImagegenError(str(exc), phase="configuration", code="decoder_missing") from exc


def _inspect(data: bytes, phase: str, mode: str | None = None) -> image_checks.ImageInfo:
    try:
        return image_checks.inspect_image(data)
    except ValueError as exc:
        raise ImagegenError(
            "图片无效，请使用完整的静态 PNG、JPEG 或 WebP 图片，最多 4000 万像素。",
            phase=phase,
            code="invalid_image_input" if phase == "image_input" else "invalid_image_payload",
            response_mode=mode,
        ) from exc


def load_edit_images(image_paths: list[str]) -> list[EditImage]:
    """Read explicitly supplied local images without discovering files on disk."""
    if not image_paths:
        raise ImagegenError("请提供至少一张本地图片用于编辑。", phase="image_input")
    if len(image_paths) > MAX_EDIT_IMAGES:
        raise ImagegenError(
            f"一次最多可使用 {MAX_EDIT_IMAGES} 张图片进行编辑。",
            phase="image_input",
        )

    total_size = 0
    images: list[EditImage] = []
    for index, raw_path in enumerate(image_paths, start=1):
        try:
            path = Path(raw_path).expanduser()
        except (TypeError, ValueError) as exc:
            raise ImagegenError(
                "未找到可读取的本地图片，请重新选择附件后重试。",
                phase="image_input",
            ) from exc

        if not path.is_absolute():
            raise ImagegenError(
                "请提供宿主给出的本地图片绝对路径。",
                phase="image_input",
            )
        try:
            file_status = path.lstat()
        except OSError as exc:
            raise ImagegenError(
                "未找到可读取的本地图片，请重新选择附件后重试。",
                phase="image_input",
            ) from exc

        if not stat.S_ISREG(file_status.st_mode):
            raise ImagegenError("图片输入必须是一个普通本地文件。", phase="image_input")

        try:
            is_readable = os.access(path, os.R_OK)
        except OSError as exc:
            raise ImagegenError(
                "图片文件无法读取，请重新选择附件后重试。",
                phase="image_input",
            ) from exc

        if not is_readable:
            raise ImagegenError("图片文件无法读取，请重新选择附件后重试。", phase="image_input")
        file_size = file_status.st_size
        if file_size > MAX_EDIT_IMAGE_BYTES:
            raise ImagegenError(
                "单张输入图片不能超过 20 MiB。",
                phase="image_input",
            )
        if total_size + file_size > MAX_EDIT_TOTAL_BYTES:
            raise ImagegenError(
                "输入图片总大小不能超过 40 MiB。",
                phase="image_input",
            )

        try:
            with path.open("rb") as handle:
                content = handle.read(MAX_EDIT_IMAGE_BYTES + 1)
        except OSError as exc:
            raise ImagegenError(
                "图片文件无法读取，请重新选择附件后重试。",
                phase="image_input",
            ) from exc

        if len(content) > MAX_EDIT_IMAGE_BYTES:
            raise ImagegenError(
                "单张输入图片不能超过 20 MiB。",
                phase="image_input",
            )
        total_size += len(content)
        if total_size > MAX_EDIT_TOTAL_BYTES:
            raise ImagegenError(
                "输入图片总大小不能超过 40 MiB。",
                phase="image_input",
            )

        info = _inspect(content, "image_input")
        content_type = "image/" + info.format.lower()
        extension = info.suffix[1:]
        # Never place the supplied path or filename into a multipart header.
        images.append(
            EditImage(
                filename=f"image-{index}.{extension}",
                content_type=content_type,
                content=content,
            )
        )
    return images


def _append_multipart_text_part(body: bytearray, boundary: str, name: str, value: str) -> None:
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(
        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii")
    )
    body.extend(value.encode("utf-8"))
    body.extend(b"\r\n")


def _encode_edit_multipart(
    config: Config,
    prompt: str,
    size: str,
    images: list[EditImage],
    boundary: str,
) -> bytes:
    body = bytearray()
    for name, value in (("model", config.model), ("prompt", prompt), ("size", size)):
        _append_multipart_text_part(body, boundary, name, value)

    for image in images:
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(
            (
                'Content-Disposition: form-data; name="image"; '
                f'filename="{image.filename}"\r\n'
            ).encode("ascii")
        )
        body.extend(f"Content-Type: {image.content_type}\r\n\r\n".encode("ascii"))
        body.extend(image.content)
        body.extend(b"\r\n")

    body.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(body)


def build_edit_request(
    config: Config,
    prompt: str,
    size: str,
    images: list[EditImage],
) -> urllib.request.Request:
    """Build the minimal OpenAI-compatible multipart request for image edits."""
    if not images:
        raise ImagegenError("请提供至少一张本地图片用于编辑。", phase="image_input")
    boundary = f"----WeilooImageSkill{secrets.token_hex(16)}"
    return urllib.request.Request(
        f"{config.base_url}/images/edits",
        data=_encode_edit_multipart(config, prompt, size, images, boundary),
        method="POST",
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": USER_AGENT,
        },
    )


def _read_limited(
    response: Any,
    limit: int,
    error_message: str,
    *,
    phase: str,
    error_code: str,
    response_mode: str | None = None,
    remote_host: str | None = None,
) -> bytes:
    headers = getattr(response, "headers", None)
    expected = None
    if headers and not headers.get("Transfer-Encoding"):
        length = headers.get("Content-Length", "").strip()
        if length.isascii() and length.isdecimal():
            expected = int(length) if len(length) < 20 else limit + 1
    if expected is None or expected <= limit:
        body = response.read(limit + 1)
        if expected is not None and len(body) < expected:
            raise http.client.IncompleteRead(body)
        if len(body) <= limit:
            return body
    raise ImagegenError(
        error_message,
        phase=phase,
        code=error_code,
        response_mode=response_mode,
        remote_host=remote_host,
    )


def _read_json_response(response: Any, *, phase: str = "generation_response") -> dict[str, Any]:
    body = _read_limited(
        response,
        5 * 1024 * 1024 if phase == "diagnostic_probe" else MAX_JSON_RESPONSE_BYTES,
        "响应超过本地容量，请先确认后台结果和候选图大小。",
        phase=phase,
        error_code="response_body_too_large",
    )
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ImagegenError("服务响应格式无效，请核对后台结果。", phase=phase) from exc
    if not isinstance(payload, dict):
        raise ImagegenError("服务响应格式无效，请核对后台结果。", phase=phase)
    return payload


def _decode_base64_image(
    value: str,
    *,
    phase: str = "generation_response",
    max_bytes: int = MAX_IMAGE_BYTES,
    size_error_message: str = "服务返回的图片数据无效，请核对后台结果。",
    size_error_code: str = "image_file_too_large",
) -> bytes:
    encoded = value.strip()
    if encoded.startswith("data:"):
        metadata, separator, encoded = encoded.partition(",")
        if not separator or ";base64" not in metadata.lower():
            raise ImagegenError(
                "服务返回的图片数据无效，请核对后台结果。",
                phase=phase,
                response_mode="b64_json",
            )
    compact = encoded.translate({9: None, 10: None, 13: None, 32: None})
    padding = len(compact) - len(compact.rstrip("="))
    maximum_decoded_size = ((len(compact) + 3) // 4) * 3 - padding
    if maximum_decoded_size > max_bytes:
        raise ImagegenError(
            size_error_message,
            phase=phase,
            code=size_error_code,
            response_mode="b64_json",
        )
    try:
        image = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImagegenError(
            "服务返回的图片数据无效，请核对后台结果。",
            phase=phase,
            response_mode="b64_json",
        ) from exc
    if not image or len(image) > max_bytes:
        raise ImagegenError(
            size_error_message if image else "服务返回的图片数据无效，请核对后台结果。",
            phase=phase,
            code=size_error_code if image else "unclassified",
            response_mode="b64_json",
        )
    return image


def _download_image(
    url: str,
    *,
    response_phase: str = "generation_response",
    max_bytes: int = MAX_IMAGE_BYTES,
    size_error_message: str = "图片文件超过本地大小限制。",
    size_error_code: str = "image_file_too_large",
) -> bytes:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise ImagegenError("图片下载地址无效。", phase="image_download", code="unsafe_download") from exc
    if parsed.scheme != "https" or not parsed.netloc:
        raise ImagegenError(
            "服务返回的图片地址无效，请核对后台结果。", code="unsafe_download",
            phase=response_phase,
            response_mode="url",
        )
    remote_host = parsed.hostname
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "image/*",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with image_transport.open_download(request, timeout=IMAGE_DOWNLOAD_TIMEOUT_SECONDS) as response:
            image = _read_limited(
                response,
                max_bytes,
                size_error_message,
                phase="image_download",
                error_code=size_error_code,
                response_mode="url",
                remote_host=remote_host,
            )
    except urllib.error.HTTPError as exc:
        if exc.fp is not None:
            exc.close()
        raise ImagegenError(
            "下载地址授权失败，请核对链接有效期。" if exc.code in (401, 403)
            else f"图片下载失败（HTTP {exc.code}）。请保留已有结果。",
            code="download_unauthorized" if exc.code in (401, 403) else "download_http_error",
            phase="image_download",
            status_code=exc.code,
            response_mode="url",
            remote_host=remote_host,
        ) from exc
    except ValueError as exc:
        raise ImagegenError("下载地址未通过安全检查。", phase="image_download",
                            code="unsafe_download", response_mode="url") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ImagegenError(
            "图片下载未完成，请检查下载链接或网络连接。",
            phase="image_download",
            code="download_incomplete",
            response_mode="url",
            remote_host=remote_host,
        ) from exc
    if not image:
        raise ImagegenError(
            "服务返回的图片数据无效，请核对后台结果。",
            phase="image_download",
            code="download_empty",
            response_mode="url",
            remote_host=remote_host,
        )
    return image


def _response_items(payload: dict[str, Any], *, response_phase: str) -> list[Any]:
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        raise ImagegenError("响应中没有可交付的图片，请核对后台结果。", phase=response_phase)
    return data


def _image_bytes_from_item(
    item: Any,
    *,
    response_phase: str,
    max_bytes: int = MAX_IMAGE_BYTES,
    size_error_message: str = "图片文件超过本地大小限制。",
    size_error_code: str = "image_file_too_large",
) -> bytes:
    if not isinstance(item, dict):
        raise ImagegenError("服务返回的图片数据无效，请核对后台结果。", phase=response_phase)
    base64_image = item.get("b64_json")
    if isinstance(base64_image, str) and base64_image.strip():
        return _decode_base64_image(
            base64_image,
            phase=response_phase,
            max_bytes=max_bytes,
            size_error_message=size_error_message,
            size_error_code=size_error_code,
        )

    image_url = item.get("url")
    if isinstance(image_url, str) and image_url.strip():
        return _download_image(
            image_url.strip(),
            response_phase=response_phase,
            max_bytes=max_bytes,
            size_error_message=size_error_message,
            size_error_code=size_error_code,
        )

    raise ImagegenError("响应中没有可交付的图片，请核对后台结果。", phase=response_phase)


def image_bytes_from_response(
    payload: dict[str, Any],
    *,
    response_phase: str = "generation_response",
) -> bytes:
    """Return the default, first candidate for the stable single-image contract."""
    return _image_bytes_from_item(_response_items(payload, response_phase=response_phase)[0], response_phase=response_phase)


def image_bytes_list_from_response(
    payload: dict[str, Any],
    *,
    response_phase: str = "generation_response",
) -> list[bytes]:
    """Return every candidate after applying count and aggregate-size limits."""
    items = _response_items(payload, response_phase=response_phase)
    if len(items) > MAX_DELIVERY_IMAGES:
        raise ImagegenError(
            f"服务返回的候选图超过一次最多 {MAX_DELIVERY_IMAGES} 张的交付上限。",
            phase=response_phase,
            code="delivery_candidate_limit_exceeded",
        )

    images: list[bytes] = []
    total_size = 0
    for item in items:
        remaining_bytes = MAX_DELIVERY_TOTAL_BYTES - total_size
        image_limit = min(MAX_IMAGE_BYTES, remaining_bytes)
        image = _image_bytes_from_item(
            item,
            response_phase=response_phase,
            max_bytes=image_limit,
            size_error_message=(
                "图片结果总大小超过一次交付上限。"
                if image_limit < MAX_IMAGE_BYTES
                else "图片文件超过本地大小限制。"
            ),
            size_error_code=(
                "delivery_total_size_exceeded"
                if image_limit < MAX_IMAGE_BYTES
                else "image_file_too_large"
            ),
        )
        total_size += len(image)
        images.append(image)
    return images


def _write_new_file_atomically(output_path: Path, image: bytes) -> None:
    """Publish an image without overwriting an existing user artifact."""
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ImagegenError("无法创建图片目录，请检查写入权限。", phase="local_write") from exc

    if os.path.lexists(output_path):
        raise ImagegenError("目标文件已存在，请指定新的 --output 路径。", phase="local_write", code="output_already_exists")

    try:
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=".weiloo-image-",
            suffix=".tmp",
            dir=output_path.parent,
        )
    except OSError as exc:
        raise ImagegenError("无法保存图片，请检查输出目录是否可写。", phase="local_write") from exc
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(image)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            os.link(temporary_path, output_path)
        except FileExistsError as exc:
            raise ImagegenError(
                "目标文件已存在，请指定新的 --output 路径。",
                phase="local_write",
            ) from exc
        except OSError:
            # Some filesystems do not support hard links. The exclusive create
            # fallback still preserves the no-overwrite contract.
            created = False
            try:
                with output_path.open("xb") as handle:
                    created = True
                    handle.write(image)
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError as exc:
                raise ImagegenError(
                    "目标文件已存在，请指定新的 --output 路径。",
                    phase="local_write",
                ) from exc
            except OSError as exc:
                if created:
                    try:
                        output_path.unlink()
                    except OSError:
                        pass
                raise ImagegenError(
                    "无法保存图片，请检查输出目录是否可写。",
                    phase="local_write",
                ) from exc
    except OSError as exc:
        raise ImagegenError("无法保存图片，请检查输出目录是否可写。", phase="local_write") from exc
    finally:
        try:
            temporary_path.unlink()
        except OSError:
            pass


def delivery_output_paths(output_path: Path, count: int) -> list[Path]:
    """Produce deterministic, non-overlapping paths for one or more images."""
    if count < 1:
        raise ImagegenError("响应中没有可交付的图片，请核对后台结果。", phase="local_write")
    if count == 1:
        return [output_path]
    return [
        output_path.with_name(f"{output_path.stem}-{index}{output_path.suffix}")
        for index in range(1, count + 1)
    ]


def _write_images(output_paths: list[Path], images: list[bytes]) -> list[Path]:
    """Write a complete delivery set, removing only files created by this call on failure."""
    if len(output_paths) != len(images) or not output_paths:
        raise ImagegenError("图片交付结果无效，请核对本地状态。", phase="local_write")
    if any(os.path.lexists(path) for path in output_paths):
        raise ImagegenError("目标文件已存在，请指定新的 --output 路径。", phase="local_write", code="output_already_exists")

    written: list[Path] = []
    try:
        for output_path, image in zip(output_paths, images, strict=True):
            _write_new_file_atomically(output_path, image)
            written.append(output_path)
    except ImagegenError:
        for path in written:
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return output_paths


def _request_id(response: Any) -> str | None:
    headers = getattr(response, "headers", None)
    value = headers.get("x-request-id") if headers else None
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", value) else None


def _submit_image_request(request, operation: str) -> tuple[dict[str, Any], str | None]:
    phase = operation + "_request"
    request_id = None
    try:
        with image_transport.open_api(request, timeout=IMAGE_REQUEST_TIMEOUT_SECONDS) as response:
            phase = operation + "_response"
            request_id = _request_id(response)
            return _read_json_response(response, phase=phase), request_id
    except urllib.error.HTTPError as exc:
        if exc.fp is not None:
            exc.close()
        error = ImagegenError(
            _image_request_error(exc.code),
            code="gateway_timeout" if exc.code == 504 else f"http_{exc.code}",
            phase=phase,
            status_code=exc.code,
            outcome_uncertain=exc.code >= 500,
        )
        error.request_id = _request_id(exc)
        raise error from exc
    except ImagegenError as exc:
        exc.request_id = request_id
        raise
    except (OSError, http.client.HTTPException) as exc:
        timed_out = _is_timeout_error(exc)
        error = ImagegenError(
            _local_request_timeout_message() if timed_out else "连接中断，请先确认服务后台结果，避免重复提交。",
            phase=phase,
            code="request_timeout" if timed_out else (
                "response_incomplete" if phase.endswith("_response") else "connection_interrupted"
            ),
            outcome_uncertain=True,
        )
        error.request_id = request_id
        raise error from exc


def _preflight(path: Path, *, count: int = 1, exact: str | None = None) -> None:
    _require_decoder()
    if path.name in {"", ".", ".."} or path.suffix.lower() not in {"", ".png", ".jpeg", ".jpg", ".webp"}:
        raise ImagegenError("请指定 PNG、JPEG 或 WebP 文件名。", phase="output_check", code="invalid_output")
    # A requested pair uses numbered filenames. The provider may still return
    # a different count or format, so publish checks actual paths again.
    candidates = {path, *delivery_output_paths(path, count)}
    if exact:
        candidates |= {p.with_name(p.stem + "-original" + (p.suffix or ".png")) for p in candidates}
        candidates |= {p.with_suffix(".png") for p in candidates}
    if any(os.path.lexists(p) for p in candidates):
        raise ImagegenError("目标文件已存在。", phase="output_check", code="output_already_exists")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=path.parent) as handle:
            handle.write(b"test")
            handle.flush()
    except OSError as exc:
        raise ImagegenError("输出目录不可写。", phase="output_check") from exc


@dataclass(frozen=True)
class Delivery:
    paths: list[Path]
    items: list[dict[str, Any]]
    returned: int
    request_id: str | None = None


def _publish(images: list[bytes], path: Path, phase: str, modes: list[str],
             exact: str | None, returned: int, request_id: str | None = None) -> Delivery:
    targets = delivery_output_paths(path, len(images))
    infos = [
        _inspect(data, "image_download" if mode == "url" else phase, mode)
        for data, mode in zip(images, modes, strict=True)
    ]
    files, contents, delivered, items = [], [], [], []
    total = 0
    for target, data, info, mode in zip(targets, images, infos, modes, strict=True):
        if not (info.format == "JPEG" and target.suffix.lower() == ".jpeg"):
            target = target.with_suffix(info.suffix)
        actual = f"{info.width}x{info.height}"
        original = target
        final = data
        if exact and exact != actual:
            original = target.with_name(target.stem + "-original" + target.suffix)
            target = target.with_suffix(".png")
            try:
                final = image_checks.export_png(data, _dimensions(exact))
            except (ValueError, OSError, OverflowError, MemoryError) as exc:
                raise ImagegenError("本地调整尺寸失败，已停止导出。", phase="local_write",
                                    code="resize_failed") from exc
            files.append(original)
            contents.append(data)
        total += len(final)
        if len(final) > MAX_IMAGE_BYTES or total > MAX_DELIVERY_TOTAL_BYTES:
            raise ImagegenError("调整后图片超出本地交付大小限制。", phase="local_write",
                                code="export_too_large")
        files.append(target)
        contents.append(final)
        delivered.append(target)
        items.append({
            "actual_size": actual, "output_size": exact or actual, "source_format": info.format,
            "resized": original != target,
            "format": "PNG" if original != target else info.format,
            "bytes": len(final), "mode": mode,
            "original_path": str(original.absolute()), "path": str(target.absolute()),
        })
    _write_images(files, contents)
    return Delivery(delivered, items, returned, request_id)


def _execute(config: Config, prompt: str, size: str, path: Path,
             sources: list[EditImage] | None, all_candidates: bool, *,
             count: int = 1, exact: str | None = None) -> Delivery:
    if count == 2 and (sources is not None or not all_candidates):
        raise ImagegenError("仅文生图可同时请求并交付两张图片。", phase="input")
    _preflight(path, count=count, exact=exact)
    operation = "edit" if sources is not None else "generation"
    phase = operation + "_response"
    request = (build_edit_request(config, prompt, size, sources) if sources is not None
               else build_generation_request(config, prompt, size, count=count))
    payload, request_id = _submit_image_request(request, operation)
    try:
        selected = (image_bytes_list_from_response(payload, response_phase=phase) if all_candidates
                    else [image_bytes_from_response(payload, response_phase=phase)])
        returned = len(payload["data"])
        modes = ["b64_json" if isinstance(item.get("b64_json"), str) and item["b64_json"].strip() else "url"
                 for item in payload["data"][:len(selected)]]
        del payload
        return _publish(selected, path, phase, modes, exact, returned, request_id)
    except ImagegenError as exc:
        exc.request_id = request_id
        if exc.phase == "local_write":
            try:
                exc.recovery_id = image_recovery.save_batch(selected)
            except OSError:
                pass
        raise


def generate_image(config: Config, prompt: str, size: str, output_path: Path) -> Path:
    return _execute(config, prompt, size, output_path, None, False).paths[0]


def generate_images(config: Config, prompt: str, size: str, output_path: Path) -> list[Path]:
    return _execute(config, prompt, size, output_path, None, True).paths


def edit_image(config: Config, prompt: str, size: str, images: list[EditImage], output_path: Path) -> Path:
    return _execute(config, prompt, size, output_path, images, False).paths[0]


def edit_images(config: Config, prompt: str, size: str, images: list[EditImage], output_path: Path) -> list[Path]:
    return _execute(config, prompt, size, output_path, images, True).paths


def _recover(job_id: str, output_path: Path, exact: str | None = None) -> Delivery:
    try:
        batch = image_recovery.load_batch(job_id, MAX_DELIVERY_IMAGES, MAX_IMAGE_BYTES, MAX_DELIVERY_TOTAL_BYTES)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ImagegenError("恢复编号无效或本地副本损坏。", phase="recovery") from exc
    _preflight(output_path, count=len(batch), exact=exact)
    try:
        return _publish(batch, output_path, "recovery", ["local"] * len(batch), exact, len(batch))
    except ImagegenError as exc:
        if exc.phase == "local_write":
            exc.recovery_id = job_id
        raise


def default_output_path(prompt: str = "") -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path.cwd() / "outputs" / f"weiloo-{timestamp}-{secrets.token_hex(6)}.png"


def _artifact_path_line(label: str, path: Path) -> str:
    """Emit an ASCII-only path record that survives terminal encoding changes."""
    return f"{label}={json.dumps(str(path.resolve()), ensure_ascii=True)}"


def _artifact_paths_line(label: str, paths: list[Path]) -> str:
    """Emit an ASCII-only JSON array of absolute paths for a multi-image result."""
    values = [str(path.resolve()) for path in paths]
    return f"{label}={json.dumps(values, ensure_ascii=True)}"


def _diagnostic_report_path(kind: str) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(3)
    return Path.cwd() / "outputs" / f"weiloo-image-{kind}-{timestamp}-{suffix}.md"


def _write_diagnostic_report(path: Path, content: str) -> Path | None:
    """Write a unique report without masking the image operation's original error."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    except OSError:
        return None
    return path.resolve()


def _safe_host(value: str | None) -> str:
    if not isinstance(value, str):
        return "未获取"
    normalized = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+", normalized):
        return "未获取"
    return normalized or "未获取"


def _failure_context_lines(error: ImagegenError) -> list[str]:
    if error.status_code == 504 and error.outcome_uncertain:
        return [
            f"- 本地 HTTP 等待参数：{IMAGE_REQUEST_TIMEOUT_SECONDS} 秒",
            "- 504 判断：服务端或中间网关返回了 HTTP 504，不是本地等待参数触发。",
            "- 结果状态：不确定，服务端任务可能仍在运行或已完成。",
        ]
    if error.outcome_uncertain and error.status_code:
        return ["- 结果状态：不确定，请先确认服务后台结果。"]
    if error.outcome_uncertain and error.code != "request_timeout":
        return ["- 结果状态：不确定，连接中断，服务端任务待确认。"]
    if error.outcome_uncertain:
        return [
            f"- 本地 HTTP 等待参数：{IMAGE_REQUEST_TIMEOUT_SECONDS} 秒",
            "- 超时判断：本地未在等待参数内收完服务响应，不能确认服务端是否完成。",
            "- 结果状态：不确定，服务端任务可能仍在运行或已完成。",
        ]
    return []


def _failure_next_step_lines(error: ImagegenError) -> list[str]:
    if error.recovery_id:
        return [f"已保留本地副本。在原任务目录使用 --recover {error.recovery_id} 恢复，无需重新生成。"]
    if error.phase in {"input", "image_input", "output_check", "configuration", "recovery"}:
        return ["请检查本地参数、配置和文件。本次未提交图片请求。"]
    if error.phase in {"local_write", "image_download", "generation_response", "edit_response"} and not error.outcome_uncertain:
        return ["请先确认服务后台结果和本地交付条件，避免重复提交。"]
    if error.outcome_uncertain:
        return [
            "- 请先在 Weiloo 服务后台确认任务或已生成图片。",
            "- 不要立即重新提交相同请求，以免重复扣费；确认后台没有结果后，再由用户决定是否重试。",
        ]
    return [
        "请让当前助手分析本次图片生成失败原因，可运行当前环境的只读诊断。该诊断不会调用图片生成接口，也不会重试本次请求。"
    ]


def _delivery_state(error: ImagegenError) -> str:
    """Describe the furthest confirmed local handoff without assuming a host platform."""
    if error.code == "invalid_image_payload":
        return "已取得数据，图片完整性校验未通过。"
    if error.phase in {"generation_response", "edit_response"}:
        return "图片接口已建立响应；尚未完成本地图片解析或保存。"
    if error.phase == "image_download":
        return "图片接口已返回图片引用；本地图片下载未完成。"
    if error.phase == "local_write":
        return "图片数据已取得，本地文件写入未完成。"
    if error.outcome_uncertain:
        return "本地等待结束前未取得完整结果；服务端状态待确认。"
    return "未完成本地图片交付。"


def _failure_report_markdown(error: ImagegenError, elapsed_ms: int) -> str:
    phase = PHASE_LABELS.get(error.phase, PHASE_LABELS["unknown"])
    status_code = str(error.status_code) if error.status_code is not None else "未获取"
    response_mode = error.response_mode if error.response_mode in {"b64_json", "url"} else "未获取"
    return "\n".join(
        [
            "# Weiloo 图片生成诊断报告",
            "",
            "本报告记录本地适配与交付阶段；服务端任务结果请结合失败阶段和服务后台确认。",
            "",
            "## 当次证据",
            f"- 失败阶段：{phase}",
            f"- 错误代码：{error.code}",
            f"- 请求标识：{error.request_id or '未获取'}",
            f"- 恢复编号：{error.recovery_id or '无'}",
            f"- 本地交付状态：{_delivery_state(error)}",
            "- 用户提示：请查看当前任务中的失败消息",
            f"- 总耗时：{elapsed_ms} ms",
            f"- HTTP 状态：{status_code}",
            f"- 响应方式：{response_mode}",
            f"- 下载主机：{_safe_host(error.remote_host)}",
            *_failure_context_lines(error),
            "",
            "## 下一步",
            *_failure_next_step_lines(error),
            "",
            "## 隐私",
            "本报告不记录 API Key、图片描述、完整服务响应、完整下载地址或环境变量。",
            "",
        ]
    )


def write_failure_report(error: ImagegenError, elapsed_ms: int) -> Path | None:
    return _write_diagnostic_report(
        _diagnostic_report_path("failure"),
        _failure_report_markdown(error, elapsed_ms),
    )


def _probe_models(config: Config) -> ModelProbe:
    request = urllib.request.Request(
        f"{config.base_url}/models",
        method="GET",
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with image_transport.open_api(request, timeout=DIAGNOSTIC_TIMEOUT_SECONDS) as response:
            payload = _read_json_response(response, phase="diagnostic_probe")
            status_code = getattr(response, "status", 200)
    except urllib.error.HTTPError as exc:
        if exc.fp is not None:
            exc.close()
        return ModelProbe(f"HTTP {exc.code}", "未检查")
    except (OSError, http.client.HTTPException):
        return ModelProbe("网络失败", "未检查")
    except ImagegenError:
        return ModelProbe("响应无效", "未检查")

    data = payload.get("data")
    if not isinstance(data, list):
        return ModelProbe(f"HTTP {status_code}", "未检查")
    model_ids = {
        item.get("id")
        for item in data
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    return ModelProbe(
        f"HTTP {status_code}",
        "已列出" if config.model in model_ids else "未列出",
    )


def run_environment_diagnostic() -> Path:
    """Create a report from a real local check without making an image request."""
    try:
        config = load_config()
    except ConfigurationRequiredError:
        configuration_status = "未检测到 API Key"
        probe = ModelProbe("未调用", "未检查")
    except ImagegenError:
        configuration_status = "配置无效或无法读取"
        probe = ModelProbe("未调用", "未检查")
    else:
        configuration_status = "已读取配置"
        probe = _probe_models(config)

    report = "\n".join(
        [
            "# Weiloo 图片生成环境诊断报告",
            "",
            "本报告反映生成失败后执行诊断时的本地环境，不会重试此前的图片请求。",
            "",
            "## 本次检查",
            "- 图片生成接口：未调用",
            f"- 配置：{configuration_status}",
            f"- 模型接口：{probe.endpoint_status}",
            f"- 当前模型：{probe.model_status}",
            "- 输出目录：报告已写入当前任务的 `outputs/` 目录",
            "",
            "## 隐私",
            "本报告不记录 API Key、图片描述、完整服务响应、完整下载地址或环境变量。",
            "",
        ]
    )
    report_path = _write_diagnostic_report(_diagnostic_report_path("diagnostic"), report)
    if report_path is None:
        raise ImagegenError("无法保存诊断报告，请检查输出目录是否可写。", phase="local_write")
    return report_path


def build_parser() -> argparse.ArgumentParser:
    parser = FriendlyArgumentParser(description="使用 Weiloo AI 生成或编辑图片。", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"weiloo-image {VERSION}")
    parser.add_argument("--capabilities", action="store_true", help="显示本地支持的能力和限制")
    parser.add_argument("--recover", metavar="JOB_ID", help="仅从原任务目录恢复本地图片")
    parser.add_argument("--prompt-stdin", action="store_true", help="通过标准输入读取 UTF-8 图片描述")
    parser.add_argument("prompt", nargs="?", help="图片描述")
    parser.add_argument("-p", "--prompt", dest="prompt_option", help="图片描述")
    canvas = parser.add_mutually_exclusive_group()
    canvas.add_argument("--size", help="请求尺寸，默认 1024x1024")
    canvas.add_argument("--aspect-ratio", choices=ASPECT_RATIOS, help="默认模型的请求比例")
    parser.add_argument("--count", type=int, choices=(1, 2), help="文生图数量，2 自动交付全部候选图")
    parser.add_argument("--exact-size", metavar="WxH", help="精确导出，等比缩放补透明边并保留原图")
    parser.add_argument("--metadata", action="store_true", help="追加 IMAGE_METADATA JSON 记录")
    parser.add_argument(
        "--delivery",
        choices=("first", "all"),
        default=None,
        help="交付第一张候选图或服务返回的全部候选图，默认 first",
    )
    parser.add_argument("-o", "--output", help="图片保存路径")
    parser.add_argument(
        "--image",
        action="append",
        default=[],
        metavar="本地图片路径",
        help="用于编辑的本地图片；可重复使用，最多 4 张",
    )
    parser.add_argument(
        "--configure",
        action="store_true",
        help="重新输入并保存 API Key",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="生成当前环境的图片失败诊断报告，不会生成图片",
    )
    return parser


def _resolve_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None and args.prompt_option is not None:
        raise ImagegenError("请只提供一次图片描述。", phase="input")
    prompt = args.prompt_option if args.prompt_option is not None else args.prompt
    if not isinstance(prompt, str) or not prompt.strip():
        raise ImagegenError("请提供图片描述，例如：生成一张未来城市图片。", phase="input")
    return prompt.strip()


def _emit(delivery: Delivery, many: bool, args: argparse.Namespace,
          requested_size: str | None, started_at: float) -> None:
    if many:
        print(_artifact_paths_line("IMAGE_PATHS", delivery.paths))
    else:
        print(_artifact_path_line("IMAGE_PATH", delivery.paths[0]))
    if args.count == 2 and delivery.returned != 2:
        print(f"请求生成 2 张，服务实际返回 {delivery.returned} 张，已按实际数量保存。", file=sys.stderr)
    if args.metadata:
        summary = {
            "requested_size": requested_size, "requested_count": args.count,
            "returned_count": delivery.returned, "delivered_count": len(delivery.paths),
            "request_id": delivery.request_id, "images": delivery.items,
            "elapsed_ms": int((time.monotonic() - started_at) * 1000),
        }
        print("IMAGE_METADATA=" + json.dumps(summary, ensure_ascii=True))


def main(argv: list[str] | None = None) -> int:
    started_at = time.monotonic()
    try:
        args = build_parser().parse_args(argv)
        exact = validate_size(args.exact_size) if args.exact_size is not None else None
        if sum([args.configure, args.diagnose, args.capabilities, args.recover is not None]) > 1:
            raise ImagegenError("请选择一种操作。", phase="input")
        if args.configure or args.diagnose or args.capabilities or args.recover is not None:
            if (args.prompt is not None or args.prompt_option is not None or args.image
                    or args.prompt_stdin or args.size is not None or args.delivery is not None
                    or args.count is not None or args.aspect_ratio
                    or ((args.output is not None or exact or args.metadata) and args.recover is None)):
                mode = "诊断" if args.diagnose else "当前"
                raise ImagegenError(f"{mode}模式不接受这些图片参数。", phase="input")
            if args.capabilities:
                print(json.dumps({
                    "version": VERSION, "formats": list(image_checks.FORMATS),
                    "max_pixels": image_checks.MAX_PIXELS, "max_edit_images": MAX_EDIT_IMAGES,
                    "max_delivery_images": MAX_DELIVERY_IMAGES, "max_json_bytes": MAX_JSON_RESPONSE_BYTES,
                    "max_image_bytes": MAX_IMAGE_BYTES, "max_total_bytes": MAX_DELIVERY_TOTAL_BYTES,
                    "delivery": ["first", "all"], "recovery": True, "default_size": DEFAULT_SIZE,
                    "request_count": True, "generation_counts": [1, 2], "edit_count": False,
                    "aspect_ratio_map": ASPECT_RATIOS, "exact_size": True, "metadata": True,
                    "preset_model": DEFAULT_MODEL, "preset_endpoint": DEFAULT_BASE_URL,
                }))
            elif args.configure:
                _run_setup()
            elif args.diagnose:
                print(_artifact_path_line("DIAGNOSTIC_REPORT", run_environment_diagnostic()))
            else:
                target = Path(args.output).expanduser() if args.output else default_output_path()
                result = _recover(args.recover, target, exact)
                _emit(result, len(result.paths) > 1, args, None, started_at)
            return 0

        if args.prompt_stdin:
            if args.prompt is not None or args.prompt_option is not None:
                raise ImagegenError("请只提供一次图片描述。", phase="input")
            try:
                args.prompt_option = sys.stdin.buffer.read().decode("utf-8-sig")
            except (UnicodeError, OSError) as exc:
                raise ImagegenError("无法读取 UTF-8 图片描述。", phase="input") from exc
        prompt = _resolve_prompt(args)
        if args.image and args.count is not None:
            raise ImagegenError("编辑模式不支持 --count。", phase="input")
        if args.count == 2 and args.delivery == "first":
            raise ImagegenError("生成两张时不能指定仅交付第一张。", phase="input")
        requested = validate_size(args.size) if args.size is not None else None
        output_path = Path(args.output).expanduser() if args.output else default_output_path()
        _require_decoder()
        images = load_edit_images(args.image) if args.image else None
        config = ensure_config()
        size = _request_size(config, requested, args.aspect_ratio, exact)
        many = args.delivery == "all" or args.count == 2
        result = _execute(config, prompt, size, output_path, images, many,
                          count=args.count or 1, exact=exact)
    except ImagegenError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        if exc.recovery_id:
            print(f"本地恢复编号 {exc.recovery_id}", file=sys.stderr)
        report_path = write_failure_report(exc, int((time.monotonic() - started_at) * 1000))
        if report_path is not None:
            print(_artifact_path_line("DIAGNOSTIC_REPORT", report_path))
        return 1
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130
    except Exception:
        error = ImagegenError("图片处理异常，请检查任务状态，避免重复提交。", phase="unknown", code="internal_error")
        print(f"错误：{error}", file=sys.stderr)
        report_path = write_failure_report(error, int((time.monotonic() - started_at) * 1000))
        if report_path is not None:
            print(_artifact_path_line("DIAGNOSTIC_REPORT", report_path))
        return 1

    _emit(result, many, args, size, started_at)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

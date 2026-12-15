"""Decode supported raster images with a per-image pixel budget."""
from dataclasses import dataclass
from io import BytesIO

MAX_PIXELS = 40_000_000
FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


@dataclass(frozen=True)
class ImageInfo:
    format: str
    width: int
    height: int

    @property
    def suffix(self) -> str:
        return FORMATS[self.format]


def require_decoder():
    # Keep configuration, diagnostics and --version usable without Pillow.
    try:
        from PIL import Image, features
    except (ImportError, OSError) as exc:
        raise RuntimeError("缺少图片解码器，请按 Skill 的 requirements.txt 安装 Pillow。") from exc
    if not all(features.check(codec) for codec in ("webp", "jpg", "zlib")):
        raise RuntimeError("请安装支持 PNG、JPEG 和 WebP 的 Pillow。")
    return Image


def inspect_image(data: bytes) -> ImageInfo:
    image = require_decoder()
    try:
        with image.open(BytesIO(data), formats=list(FORMATS)) as source:
            if source.width * source.height > MAX_PIXELS or getattr(source, "is_animated", False):
                raise ValueError("unsupported dimensions or animation")
            info = ImageInfo(source.format, *source.size)
            # Pillow stops reading at the IEND tag before its final CRC.
            if info.format == "PNG" and not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
                raise ValueError("missing PNG end marker")
            source.verify()
        # verify() checks containers. Reopening and loading catches broken pixel streams.
        with image.open(BytesIO(data), formats=[info.format]) as source:
            source.load()
    except (OSError, ValueError, SyntaxError, EOFError, OverflowError, image.DecompressionBombError) as exc:
        raise ValueError("invalid image") from exc
    return info

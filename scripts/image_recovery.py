"""Store complete, validated batches only after a failed local publication."""
import hashlib
import json
from pathlib import Path
import re
import stat
import secrets


def _root() -> Path:
    return Path.cwd() / "outputs" / "recovery"


def save_batch(images: list[bytes]) -> str:
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    folder = root / ("job-" + secrets.token_hex(8))
    folder.mkdir(mode=0o700)
    files = []
    try:
        checksums = []
        for index, image in enumerate(images):
            path = folder / f"{index}.bin"
            files.append(path)
            path.write_bytes(image)
            checksums.append(hashlib.sha256(image).hexdigest())
        manifest = folder / "manifest.json"
        files.append(manifest)
        manifest.write_text(json.dumps(checksums), encoding="ascii")
    except OSError:
        for path in files:
            path.unlink(missing_ok=True)
        folder.rmdir()
        raise
    return folder.name


def _read_file(path: Path, limit: int) -> bytes:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("invalid recovery file")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("invalid size")
    return data


def load_batch(job_id: str, count: int, single: int, total: int) -> list[bytes]:
    if not re.fullmatch(r"job-[a-f0-9]{16}", job_id):
        raise ValueError("invalid recovery ID")
    folder = _root() / job_id
    if folder.resolve().parent != _root().resolve() or folder.is_symlink():
        raise ValueError("invalid recovery folder")
    hashes = json.loads(_read_file(folder / "manifest.json", 1024))
    if not isinstance(hashes, list) or not 1 <= len(hashes) <= count:
        raise ValueError("invalid manifest")
    images = []
    for index, checksum in enumerate(hashes):
        data = _read_file(folder / f"{index}.bin", min(total, single))
        if hashlib.sha256(data).hexdigest() != checksum:
            raise ValueError("damaged recovery data")
        images.append(data)
        total -= len(data)
    return images

import os
import stat
import struct
import zlib
from pathlib import Path

from nexusai.providers.ollama import ProviderError


def clean_png(data: bytes, width: int, height: int) -> bytes:
    """Validate the PNG envelope and drop provider text/EXIF (including workflow prompts)."""
    signature = b"\x89PNG\r\n\x1a\n"
    if data.startswith(signature):
        offset = len(signature)
        chunks = [signature]
        compressed = bytearray()
        while offset + 12 <= len(data):
            length, kind = struct.unpack_from(">I4s", data, offset)
            end = offset + 12 + length
            if end > len(data):
                break
            payload = data[offset + 8:end - 4]
            if zlib.crc32(kind + payload) != struct.unpack_from(">I", data, end - 4)[0]:
                break
            if offset == len(signature):
                if kind != b"IHDR" or length != 13:
                    break
                png_width, png_height, depth, color, compression, filtering, interlace = (
                    struct.unpack(">IIBBBBB", payload)
                )
                if (
                    (png_width, png_height) != (width, height) or depth != 8
                    or color not in {2, 6} or compression or filtering or interlace
                ):
                    break
                stride = width * (3 if color == 2 else 4) + 1
            elif kind == b"IHDR":
                break
            if kind in {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS"}:
                chunks.append(data[offset:end])
            elif not kind[0] & 0x20:
                break
            if kind == b"IDAT":
                compressed.extend(payload)
            if kind == b"IEND":
                if compressed and length == 0 and end == len(data):
                    decoder = zlib.decompressobj()
                    try:
                        pixels = decoder.decompress(compressed, stride * height + 1)
                    except zlib.error:
                        break
                    if (
                        len(pixels) == stride * height and decoder.eof and not decoder.unused_data
                        and all(pixel <= 4 for pixel in pixels[::stride])
                    ):
                        return b"".join(chunks)
                break
            offset = end
    raise ProviderError("invalid_image_output", "ComfyUI returned an invalid PNG or dimensions")


def asset_root(data_dir: Path, configured: Path | None) -> Path:
    return configured.expanduser() if configured else data_dir / "generated-assets"


def asset_path(root: Path, relative_path: str) -> Path:
    path = root / relative_path
    if (
        relative_path in {"", ".", ".."} or Path(relative_path).name != relative_path or root.is_symlink()
        or path.is_symlink() or path.resolve().parent != root.resolve()
    ):
        raise ValueError("Invalid asset path")
    return path


def write_asset(root: Path, name: str, data: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = asset_path(root, name)
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
        except BaseException:
            os.unlink(path.name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)
    return path


def delete_asset_file(root: Path, filename: str) -> None:
    path = asset_path(root, filename)
    try:
        dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        try:
            os.unlink(path.name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(dir_fd)


def read_asset(root: Path, filename: str, expected_bytes: int) -> bytes:
    path = asset_path(root, filename)
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode) or info.st_size != expected_bytes
                or info.st_size > 16 * 1024**2
            ):
                raise ValueError("Invalid asset file")
            data = file.read(expected_bytes + 1)
            if len(data) != expected_bytes:
                raise ValueError("Asset changed during retrieval")
            return data
    finally:
        os.close(dir_fd)

"""Validate the bounded screenshot format and discard ancillary metadata."""
import os
import stat
import struct
import zlib
from pathlib import Path

LIMIT = 4 * 1024 * 1024
MAGIC = b"\x89PNG\r\n\x1a\n"


def check_private(info, directory=False):
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or (not directory and info.st_nlink != 1)):
        raise ValueError("unsafe file ownership or permissions")


def screenshot(home: Path, project: str, earliest: int, now: int) -> bytes | None:
    # Only validated project slugs enter here. Never follow producer links or FIFOs.
    if not project.isascii() or not project.replace("-", "").isalnum():
        raise ValueError("invalid project")
    path = home / (project + ".png")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        check_private(info)
        if not earliest <= int(info.st_mtime) <= now:
            return None
        if info.st_size > LIMIT:
            raise ValueError("image too large")
        data = stream.read(LIMIT + 1)
    return clean_png(data)


def clean_png(data):
    if len(data) > LIMIT or not data.startswith(MAGIC):
        raise ValueError("invalid PNG")
    offset, count, expected = 8, 0, 0
    compressed = bytearray()
    output = bytearray(MAGIC)
    finished = False
    while offset + 12 <= len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        end = offset + size + 12
        count += 1
        if end > len(data) or count > 4096 or not tag.isalpha():
            raise ValueError("invalid chunk")
        body = data[offset + 8:end - 4]
        if zlib.crc32(tag + body) != int.from_bytes(data[end - 4:end], "big"):
            raise ValueError("bad CRC")
        if count == 1:
            if tag != b"IHDR" or size != 13:
                raise ValueError("missing header")
            width, height, depth, color, method, filtering, interlace = struct.unpack(">IIBBBBB", body)
            if not (0 < width <= 8192 and 0 < height <= 8192 and width * height <= 12_000_000
                    and color in (2, 6) and (depth, method, filtering, interlace) == (8, 0, 0, 0)):
                raise ValueError("unsupported screenshot")
            stride = 1 + width * (3 if color == 2 else 4)
            expected = height * stride
        elif tag == b"IDAT" and not finished:
            compressed.extend(body)
        elif tag == b"IEND" and not size and compressed and end == len(data):
            decoder = zlib.decompressobj()
            rows = decoder.decompress(compressed, expected + 1)
            if (not decoder.eof or decoder.unused_data or len(rows) != expected
                    or any(value > 4 for value in rows[::stride])):
                raise ValueError("invalid pixel data")
            output.extend(data[offset:end])
            return bytes(output)
        elif tag[0:1].islower() and tag not in (b"acTL", b"fcTL", b"fdAT", b"tRNS"):
            # Remove optional metadata, including text and location data.
            finished = finished or bool(compressed)
            offset = end
            continue
        else:
            raise ValueError("unsupported PNG chunk")
        output.extend(data[offset:end])
        offset = end
    raise ValueError("truncated PNG")

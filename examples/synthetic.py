"""Offline synthetic status for the 'demo' project. No capture or network."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import zlib


def chunk(name, data):
    return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))


def make_png():
    pixels = (b"\0" + b"\x18\xa9\x86" * 96 + b"\x34\x44\x5b" * 32) * 24
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 128, 24, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    home = Path(sys.argv[1])
    with tempfile.NamedTemporaryFile(dir=home, delete=False) as file:
        file.write(make_png())
    os.replace(file.name, home / "demo.png")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(json.dumps({"observed_at": now, "captured_at": now,
                      "summary": "Synthetic check: 3 of 4 sample cases passed."}))

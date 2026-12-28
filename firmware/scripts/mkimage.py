#!/usr/bin/env python3
"""Write a U-Boot legacy image (uImage / uramdisk) without u-boot-tools."""
import argparse
import struct
import sys
import zlib
from pathlib import Path

MAGIC = 0x27051956
OS_LINUX = 5
ARCH_ARM = 2
TYPES = {"kernel": 2, "ramdisk": 3}
COMP = {"none": 0, "gzip": 1}


def uimage(data: bytes, kind: str, comp: str, load: int, entry: int,
           name: str, timestamp: int) -> bytes:
    header = bytearray(64)
    struct.pack_into(">I", header, 0, MAGIC)
    struct.pack_into(">I", header, 4, 0)          # header CRC placeholder
    struct.pack_into(">I", header, 8, timestamp)
    struct.pack_into(">I", header, 12, len(data))
    struct.pack_into(">I", header, 16, load)
    struct.pack_into(">I", header, 20, entry)
    struct.pack_into(">I", header, 24, zlib.crc32(data) & 0xffffffff)
    header[28] = OS_LINUX
    header[29] = ARCH_ARM
    header[30] = TYPES[kind]
    header[31] = COMP[comp]
    raw_name = name.encode("ascii", "replace")[:31]
    header[32:32 + len(raw_name)] = raw_name
    struct.pack_into(">I", header, 4, zlib.crc32(header) & 0xffffffff)
    return bytes(header) + data


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=sorted(TYPES))
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--comp", choices=sorted(COMP), default="none")
    parser.add_argument("--load", type=lambda s: int(s, 0), default=0)
    parser.add_argument("--entry", type=lambda s: int(s, 0), default=0)
    parser.add_argument("--name", default="plutosky-stream")
    parser.add_argument("--timestamp", type=lambda s: int(s, 0), default=0)
    args = parser.parse_args()
    data = args.input.read_bytes()
    args.output.write_bytes(uimage(data, args.kind, args.comp, args.load,
                                   args.entry, args.name, args.timestamp))
    print(f"{args.output}: {len(data)} bytes data, type={args.kind}, comp={args.comp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

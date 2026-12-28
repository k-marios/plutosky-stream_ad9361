#!/usr/bin/env python3
"""Extract the U-Boot partition from a Zynq-7000 BOOT.bin and wrap it in ELF.

The vendor SD image contains FSBL, bitstream and U-Boot, but not standalone
u-boot.elf. The Zynq partition header tables identify the U-Boot partition by
its load address (0x04000000). This script extracts that partition and wraps
the raw ARM image in a minimal ELF32 executable so bootgen can consume it.
"""
import argparse
import struct
from pathlib import Path

U_BOOT_LOAD = 0x04000000


def image_header_table(blob: bytes):
    # The version field of the image header table is 0x01020000. Scan word
    # aligned after the ARM vector/boot header; this tolerates bootgen's
    # header padding while still validating the adjacent total_images field.
    for off in range(0x20, len(blob) - 16, 4):
        if blob[off:off + 4] != b"\x00\x00\x02\x01":
            continue
        _version, images, _x08, first_ih = struct.unpack_from("<IIII", blob, off)
        if 1 <= images <= 32 and first_ih:
            return off, images, first_ih
    raise ValueError("Zynq image header table 0x01020000 not found")


def partitions(blob: bytes):
    iht, images, first_ih = image_header_table(blob)
    ih = first_ih * 4
    if ih + 16 > len(blob):
        raise ValueError("image header outside image")
    _next_ih, pht_words, _x08, _x0c = struct.unpack_from("<IIII", blob, ih)
    pht = pht_words * 4
    if pht + images * 0x40 > len(blob):
        raise ValueError("partition header table outside image")
    out = []
    for index in range(images):
        hdr = pht + index * 0x40
        (_enc, _unenc, total_words, load, entry, data_words,
         attribute, sections, checksum_off, ih_words) = struct.unpack_from(
            "<10I", blob, hdr)
        out.append({
            "index": index,
            "header": hdr,
            "length": total_words * 4,
            "data": data_words * 4,
            "load": load,
            "entry": entry,
            "attribute": attribute,
            "sections": sections,
            "image_header_words": ih_words,
        })
    return iht, out


def wrap_elf(payload: bytes, load: int, entry: int) -> bytes:
    payload_off = 0x1000
    ehdr = bytearray(52)
    ehdr[0:4] = b"\x7fELF"
    ehdr[4] = 1      # ELFCLASS32
    ehdr[5] = 1      # ELFDATA2LSB
    ehdr[6] = 1      # EV_CURRENT
    ehdr[16:18] = struct.pack("<H", 2)       # ET_EXEC
    ehdr[18:20] = struct.pack("<H", 40)      # EM_ARM
    ehdr[20:24] = struct.pack("<I", 1)       # e_version
    ehdr[24:28] = struct.pack("<I", entry)   # e_entry
    ehdr[28:32] = struct.pack("<I", 52)      # e_phoff
    ehdr[32:36] = struct.pack("<I", 0)       # e_shoff
    ehdr[36:40] = struct.pack("<I", 0)       # e_flags
    ehdr[40:42] = struct.pack("<H", 52)      # e_ehsize
    ehdr[42:44] = struct.pack("<H", 32)      # e_phentsize
    ehdr[44:46] = struct.pack("<H", 1)       # e_phnum
    ehdr[46:48] = struct.pack("<H", 40)      # e_shentsize
    ehdr[48:50] = struct.pack("<H", 0)       # e_shnum
    ehdr[50:52] = struct.pack("<H", 0)       # e_shstrndx
    phdr = struct.pack("<IIIIIIII", 1, payload_off, load, load,
                       len(payload), len(payload), 5, 0x1000)
    out = bytearray(payload_off)
    out[0:52] = ehdr
    out[52:84] = phdr
    out += payload
    return bytes(out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path, help="vendor Zynq BOOT.bin")
    parser.add_argument("output", type=Path, help="output u-boot.elf")
    args = parser.parse_args()

    blob = args.image.read_bytes()
    _, parts = partitions(blob)
    uboot = next((p for p in parts if p["load"] == U_BOOT_LOAD), None)
    if uboot is None:
        raise SystemExit(f"no U-Boot partition at load 0x{U_BOOT_LOAD:08x}")
    start = uboot["data"]
    end = start + uboot["length"]
    if end > len(blob):
        raise SystemExit("U-Boot partition extends past the image")
    payload = blob[start:end]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(wrap_elf(payload, uboot["load"], uboot["entry"]))
    print(f"U-Boot partition {uboot['index']}: {len(payload)} bytes, "
          f"load 0x{uboot['load']:08x} -> {args.output}")


if __name__ == "__main__":
    main()

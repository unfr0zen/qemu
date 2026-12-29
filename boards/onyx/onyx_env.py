#!/usr/bin/env python3
"""Build an Onyx working NAND from a diamond3 logical NAND.

Seed env0/env1 with bootside, brightness and nlmodel=Display-4.x. Copy the
system-config, root0 and root1 volumes verbatim, including their per-unit
state and diamond3 firmware. No UBIFS filesystem contents are edited.
Embed the supplied Onyx U-Boot .imx image in the NAND boot partition, with
the boot blocks the mask ROM finds it by. The source is read-only and the
output must not already exist.

--boot-blocks NAND writes only those boot blocks, into an image without them.
"""
import argparse
from pathlib import Path
import struct
import zlib


NAND_SIZE = 512 * 1024 * 1024
PEB_SIZE = 128 * 1024
UBI_START = 4 * 1024 * 1024
UBI_END = 504 * 1024 * 1024
ENV_SIZE = 65536
RECORD_SIZE = 172
LAYOUT_VOLUME = 0x7fffefff
COPIED_VOLUMES = (b"system-config", b"root0", b"root1")
UBOOT_OFFSETS = (0x100400, 0x280400)

# The FCB as the units carry it: 2 KiB pages with 64 spare bytes, 64 pages a
# block, BCH4 over 512-byte chunks behind 10 metadata bytes, the two U-Boot
# copies at pages 0x200 and 0x500 (0xce pages each) and the DBBT at 0x100.
FCB = (struct.pack("<I4s2I4x3I12x6I36x6I", 0xfffffb2a, b"FCB ", 0x01000000, 0x06193c50,
                   2048, 2112, 64, 2, 512, 512, 2, 10, 3,
                   0x200, 0x500, 0xce, 0xce, 0x100, 0x7e2),
       struct.pack("<2I120x", 4, 0x800))
# BCH40 of the two chunks above; an all-zero chunk has all-zero parity.
FCB_PARITY = (
    bytes.fromhex("d951270ae6d149828cfee574fd1852c7df0f37a961a988e2d32537bd5cd9780a25"
                  "016306231b71223dd37a2ddb7f5eb58f9a501d99a467e8a9885e50af11892994"),
    bytes.fromhex("fde1401e4299c1bf635986b2b4e0cf4e9531071014720df9776b1e4f1709ee4998"
                  "14e89ad61036e63f512c6a901a12c29d891487984d6c9a4c748f6e01f50882d4"),
)
DBBT = struct.pack("<I4sI", 0, b"DBBT", 0x01000000)


def ubi_crc(data):
    return zlib.crc32(data) ^ 0xffffffff


def read_headers(source):
    """Map the newest physical block for each UBI volume/logical block."""
    blocks = {}
    for offset in range(UBI_START, UBI_END, PEB_SIZE):
        source.seek(offset)
        ec = source.read(64)
        if ec[:4] != b"UBI#":
            continue
        if struct.unpack_from(">I", ec, 60)[0] != ubi_crc(ec[:60]):
            continue
        vid_offset, data_offset = struct.unpack_from(">II", ec, 16)
        if (vid_offset, data_offset) != (0x800, 0x1000):
            raise ValueError("source requires 2 KiB pages and 4 KiB UBI data offsets")
        source.seek(offset + vid_offset)
        vid = source.read(64)
        if vid[:4] != b"UBI!" or struct.unpack_from(">I", vid, 60)[0] != ubi_crc(vid[:60]):
            continue
        volume, lnum = struct.unpack_from(">II", vid, 8)
        sequence = struct.unpack_from(">Q", vid, 40)[0]
        key = volume, lnum
        if key not in blocks or sequence > blocks[key][0]:
            blocks[key] = sequence, offset
    return blocks


def read_block(source, offset):
    source.seek(offset)
    return source.read(PEB_SIZE)


def environment(data):
    env = data[:ENV_SIZE]
    if len(env) != ENV_SIZE or struct.unpack_from("<I", env)[0] != zlib.crc32(env[5:]):
        raise ValueError("environment CRC does not match the 64 KiB redundant format")
    pairs = dict(item.split(b"=", 1) for item in env[5:].split(b"\0\0", 1)[0].split(b"\0")
                 if b"=" in item)
    return env[4], pairs


def encode_environment(values, generation):
    payload = b"\0".join(key + b"=" + value for key, value in values.items()) + b"\0\0"
    payload = payload.ljust(ENV_SIZE - 5, b"\0")
    return struct.pack("<IB", zlib.crc32(payload), generation) + payload


def seed_block(template, volume, lnum, sequence, payload):
    """Reuse source geometry, with fresh VID metadata and a raw payload."""
    block = bytearray(template[:0x1000] + b"\xff" * (PEB_SIZE - 0x1000))
    vid = bytearray(block[0x800:0x840])
    vid[6] = 0  # Not a wear-levelling copy.
    struct.pack_into(">II", vid, 8, volume, lnum)
    struct.pack_into(">II", vid, 16, 0, 0)  # Dynamic volumes have no data-size/used-LEBs fields.
    struct.pack_into(">I", vid, 32, 0)
    struct.pack_into(">Q", vid, 40, sequence)
    struct.pack_into(">I", vid, 60, ubi_crc(vid[:60]))
    block[0x800:0x840] = vid
    block[0x1000:0x1000 + len(payload)] = payload
    return block


def read_uboot(path):
    image = path.read_bytes()
    if len(image) < 44 or image[:3] != b"\xd1\x00\x20" or image[3] not in (0x40, 0x41):
        raise ValueError("U-Boot must be an IVT-wrapped Onyx .imx image")
    entry, boot_data, address = (struct.unpack_from("<I", image, offset)[0]
                                 for offset in (4, 16, 20))
    offset = boot_data - address
    if offset < 32 or offset + 12 > len(image):
        raise ValueError("U-Boot boot-data pointer is outside the image")
    start, size, plugin = struct.unpack_from("<III", image, offset)
    if (address - start != 0x400 or plugin != 0 or size < 0x420 or size > 0x180000 or
            len(image) > size - 0x400 or len(image) > 0x17fc00):
        raise ValueError("unsupported Onyx NAND U-Boot image layout")
    if (start < 0x80000000 or start + size > 0x88000000 or
            not address <= entry <= address + len(image) - 4):
        raise ValueError("U-Boot loads outside Onyx RAM or enters outside its payload")
    return image


def write_uboot(output, image):
    for offset in UBOOT_OFFSETS:
        output.seek(offset)
        output.write(image)


def has_boot_blocks(nand):
    nand.seek(32 + 4)
    fcb = nand.read(4)
    nand.seek(4 * PEB_SIZE + 4)
    return fcb + nand.read(4) == b"FCB DBBT"


def write_boot_blocks(output):
    """The mask ROM reads four FCB copies from blocks 0-3 (each a raw page:
    32 metadata bytes, then 128-byte chunks with their parity) and four DBBT
    copies from blocks 4-7."""
    page = bytes(32) + b"".join(chunk + parity for chunk, parity in zip(FCB, FCB_PARITY))
    for block in range(8):
        output.seek(block * PEB_SIZE)
        output.write((page if block < 4 else DBBT).ljust(2048, b"\0"))


def rom_refusal(path, closed):
    """Why the mask ROM would not start this NAND's U-Boot, or None."""
    with path.open("rb") as nand:
        if not has_boot_blocks(nand):
            return f"{path} has no boot blocks: add them with onyx_env.py --boot-blocks"
        nand.seek(UBOOT_OFFSETS[0])
        address, csf = struct.unpack("<20x2I4x", nand.read(32))
        nand.seek(UBOOT_OFFSETS[0] + max(csf - address, 0))
        if closed and (not csf or nand.read(1) != b"\xd4"):
            return ("closed fuses need a signed U-Boot, and this NAND's is not: "
                    "add -machine secure-boot=off")
    return None


def seed(source_path, output_path, uboot_path):
    if source_path.stat().st_size != NAND_SIZE:
        raise ValueError("source must be a 512 MiB logical NAND, without OOB")
    image = read_uboot(uboot_path)
    with source_path.open("rb") as source:
        blocks = read_headers(source)
        layouts = [value for (volume, _), value in blocks.items() if volume == LAYOUT_VOLUME]
        if not layouts:
            raise ValueError("source has no valid UBI layout volume")
        layout = read_block(source, max(layouts)[1])
        records, copies, volume_ids = {}, {}, {}
        for volume in range(128):
            record = layout[0x1000 + volume * RECORD_SIZE:0x1000 + (volume + 1) * RECORD_SIZE]
            length = struct.unpack_from(">H", record, 14)[0]
            name = record[16:16 + length]
            if name not in (b"env0", b"env1") + COPIED_VOLUMES:
                continue
            if struct.unpack_from(">I", record, 168)[0] != ubi_crc(record[:168]):
                raise ValueError("source volume-table CRC is invalid")
            if record[12] != 1 or record[13] != 0:
                raise ValueError("source volume must be dynamic and not updating")
            records[name] = record
            volume_ids[name] = volume
            if name in (b"env0", b"env1") and (volume, 0) in blocks:
                block = read_block(source, blocks[volume, 0][1])
                try:
                    copies[name] = environment(block[0x1000:]), block
                except ValueError:
                    pass  # The other redundant copy may still be valid.
        if len(records) != 5 or not copies:
            raise ValueError("source needs env0, env1, system-config, root0, root1 "
                             "and at least one valid environment")
        names = list(copies)
        active = names[0]
        if len(names) == 2:
            a, b = (copies[name][0][0] for name in names)
            if (a == 255 and b == 0) or (not (a == 0 and b == 255) and b > a):
                active = names[1]
        _, original = copies[active][0]
        values = {
            b"bootside": original.get(b"bootside", b"0"),
            b"brightness": original.get(b"brightness", b"0"),
            b"nlmodel": b"Display-4.x",
        }
        if values[b"bootside"] not in (b"0", b"1"):
            raise ValueError("source bootside must be 0 or 1")
        if not values[b"brightness"].isdigit() or int(values[b"brightness"]) > 4095:
            raise ValueError("source brightness must be 0..4095")
        empty = bytes(168) + struct.pack(">I", ubi_crc(bytes(168)))
        table = bytearray(empty * 128)
        for name, record in records.items():
            start = volume_ids[name] * RECORD_SIZE
            table[start:start + RECORD_SIZE] = record
        template = copies[active][1]
        sequence = max(value[0] for value in blocks.values()) + 1
        output_blocks = [seed_block(layout, LAYOUT_VOLUME, i, sequence + i, table)
                         for i in range(2)]
        output_blocks.extend(seed_block(template, volume_ids[name], 0, sequence + i + 2,
                                        encode_environment(values, 1 - i))
                             for i, name in enumerate((b"env0", b"env1")))
        copied_ids = {volume_ids[name] for name in COPIED_VOLUMES}
        copied_offsets = [offset for (volume, _), (_, offset) in sorted(blocks.items())
                          if volume in copied_ids]
    with output_path.open("xb") as output, source_path.open("rb") as source:
        erased = b"\xff" * (1024 * 1024)
        for _ in range(512):
            output.write(erased)
        output.seek(UBI_START)
        for block in output_blocks:
            output.write(block)
        for offset in copied_offsets:
            output.write(read_block(source, offset))
        write_boot_blocks(output)
        write_uboot(output, image)
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?", help="diamond3 logical NAND; read-only")
    parser.add_argument("output", type=Path, nargs="?", help="new Onyx NAND; must not exist")
    parser.add_argument("--uboot", type=Path, help="Onyx U-Boot .imx to embed")
    parser.add_argument("--boot-blocks", type=Path, metavar="NAND",
                        help="write the mask ROM's boot blocks if this image lacks them")
    args = parser.parse_args()
    if not args.boot_blocks and not (args.source and args.output and args.uboot):
        parser.error("source, output and --uboot are required")
    try:
        if args.boot_blocks:
            with args.boot_blocks.open("r+b") as nand:
                if not has_boot_blocks(nand):
                    write_boot_blocks(nand)
            return
        values = seed(args.source, args.output, args.uboot)
    except (OSError, ValueError) as error:
        parser.exit(1, f"onyx-env: {error}\n")
    print("Created NAND with env0, env1, system-config, root0, root1: " +
          ", ".join(f"{key.decode()}={value.decode()}" for key, value in values.items()))


if __name__ == "__main__":
    main()

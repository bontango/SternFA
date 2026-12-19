#!/usr/bin/env python3
"""
sternfa_rom.py - put game ROMs into a SternFA SD card image and keep the CRC right.

SternFA card layout (rtl/common/SD_Card.vhd):
    slot n starts at sector 660 + n * 128  (byte offset (660 + n*128) * 512)
    each slot is 64 KByte:
        0000h-1FFFh  game, 8 KByte = four 2 KByte chips U1, U2, U5, U6
        ...          zero padding
        FFFEh-FFFFh  CRC16-CCITT (poly 1021h, start FFFFh, not reflected)
                     over the first 32 KByte of the slot, high byte first

Commands
    check   list slots and whether their CRC is valid
    put     write a ROM into a slot and recompute the CRC
    fix     recompute and store the CRC of a slot after hand-patching it
    slot    build a standalone 64 KByte slot file (ROM + padding + CRC)
    extract copy the 8 KByte game out of a slot

Examples
    python3 sternfa_rom.py check SternFA_SD_098_CRC.img
    python3 sternfa_rom.py put   SternFA_SD_098_CRC.img 12 my_mod.bin
    python3 sternfa_rom.py put   card.img 12 --chips u1.716 u2.716 u5.716 u6.716
    python3 sternfa_rom.py fix   card.img 12
    python3 sternfa_rom.py slot  my_mod.bin my_mod_64k.bin
    python3 sternfa_rom.py extract card.img 12 orig_012.bin

The image argument can also be a raw device: /dev/sdX on Linux, /dev/rdiskN on macOS
(sudo), or \\\\.\\PhysicalDriveN on Windows (run the terminal as Administrator). Double-check the device name - this writes raw sectors.
"""
import argparse
import os
import sys

FIRST_SECTOR = 660
SECTOR = 512
SLOT_SIZE = 0x10000          # 64 KByte, 128 sectors
CRC_LEN = 0x8000             # CRC covers the first 32 KByte
GAME_SIZE = 0x2000           # 8 KByte game
CHIP_SIZE = 0x800            # one 2 KByte ROM chip
MAX_SLOT = 255               # DIP selection is 0..255 (stock card has 0..237)
MARKER = b"this is SD image"


def crc16_ccitt(data: bytes, crc: int = 0xFFFF) -> int:
    """CRC-16/CCITT-FALSE, as rtl/common/crc16_ccitt.vhd and roms/add_crc16_move.c."""
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def slot_offset(n: int) -> int:
    if not 0 <= n <= MAX_SLOT:
        sys.exit(f"slot {n} out of range 0..{MAX_SLOT}")
    return (FIRST_SECTOR + n * (SLOT_SIZE // SECTOR)) * SECTOR


def build_slot(rom: bytes, pad: int = 0x00) -> bytes:
    """ROM + padding to 64K, CRC over first 32K in the last two bytes."""
    if len(rom) > CRC_LEN:
        sys.exit(f"ROM is {len(rom)} bytes; only up to {CRC_LEN} (32 KByte) is covered by the "
                 f"CRC and loaded sensibly. SternFA games are {GAME_SIZE} bytes.")
    if len(rom) != GAME_SIZE:
        print(f"note: ROM is {len(rom)} bytes, a SternFA game is {GAME_SIZE} (8 KByte, U1 U2 U5 U6).",
              file=sys.stderr)
    body = bytearray(rom) + bytes([pad]) * (SLOT_SIZE - len(rom))
    crc = crc16_ccitt(body[:CRC_LEN])
    body[SLOT_SIZE - 2] = crc >> 8
    body[SLOT_SIZE - 1] = crc & 0xFF
    return bytes(body)


def slot_status(slot: bytes):
    stored = (slot[SLOT_SIZE - 2] << 8) | slot[SLOT_SIZE - 1]
    calc = crc16_ccitt(slot[:CRC_LEN])
    return stored, calc


def read_rom(args) -> bytes:
    if args.chips:
        parts = []
        for name in args.chips:
            with open(name, "rb") as f:
                d = f.read()
            if len(d) != CHIP_SIZE:
                sys.exit(f"{name}: {len(d)} bytes, expected {CHIP_SIZE} (2 KByte chip)")
            parts.append(d)
        return b"".join(parts)
    if not args.rom:
        sys.exit("give a ROM file or --chips U1 U2 U5 U6")
    with open(args.rom, "rb") as f:
        return f.read()


def open_image(path: str, write: bool):
    try:
        return open(path, "r+b" if write else "rb")
    except PermissionError:
        sys.exit(f"{path}: permission denied (raw devices need sudo)")


def image_size(f) -> float:
    """Size in bytes. Raw disks on Windows (\\\\.\\PhysicalDriveN) report 0 or refuse,
    so treat them as unbounded and let the reads stop at the end-of-games marker."""
    try:
        f.seek(0, os.SEEK_END)
        size = f.tell()
    except OSError:
        size = 0
    return size if size > 0 else float("inf")


def read_slot(f, n: int) -> bytes:
    off = slot_offset(n)
    f.seek(off)
    data = f.read(SLOT_SIZE)
    if len(data) != SLOT_SIZE:
        sys.exit(f"image too short for slot {n} (needs {off + SLOT_SIZE} bytes)")
    return data


def cmd_check(args):
    with open_image(args.image, False) as f:
        size = image_size(f)
        lo, hi = (args.slot, args.slot) if args.slot is not None else (0, MAX_SLOT)
        good = bad = 0
        for n in range(lo, hi + 1):
            off = slot_offset(n)
            if off + SLOT_SIZE > size:
                break
            f.seek(off)
            try:
                slot = f.read(SLOT_SIZE)
            except OSError:
                break
            if len(slot) != SLOT_SIZE:
                break
            if slot.startswith(MARKER):
                text = slot[:32].split(b"\r")[0].decode("ascii", "replace").strip()
                print(f"slot {n:3}: '{text}' - end of games")
                break
            stored, calc = slot_status(slot)
            ok = stored == calc
            good += ok
            bad += not ok
            if args.verbose or not ok or args.slot is not None:
                print(f"slot {n:3}: stored {stored:04X} calc {calc:04X}  {'OK' if ok else 'BAD'}")
        print(f"{good} slots with valid CRC, {bad} without (unused filler slots are normally BAD)")


def cmd_put(args):
    slot = build_slot(read_rom(args), args.pad)
    with open_image(args.image, True) as f:
        off = slot_offset(args.slot)
        if off + SLOT_SIZE > image_size(f):
            sys.exit(f"image too short for slot {args.slot}")
        old = read_slot(f, args.slot)
        if old.startswith(MARKER) and not args.force:
            sys.exit(f"slot {args.slot} holds the end-of-games marker; use --force to overwrite")
        if args.backup:
            with open(args.backup, "wb") as b:
                b.write(old)
            print(f"old slot saved to {args.backup}")
        f.seek(off)
        f.write(slot)
        f.flush()
        os.fsync(f.fileno())
        stored, calc = slot_status(read_slot(f, args.slot))
    print(f"slot {args.slot}: written at byte {off} (sector {off // SECTOR}), CRC {stored:04X}"
          f" {'OK' if stored == calc else 'MISMATCH'}")


def cmd_fix(args):
    with open_image(args.image, True) as f:
        slot = bytearray(read_slot(f, args.slot))
        stored, calc = slot_status(slot)
        if stored == calc:
            print(f"slot {args.slot}: CRC {calc:04X} already correct")
            return
        f.seek(slot_offset(args.slot) + SLOT_SIZE - 2)
        f.write(bytes([calc >> 8, calc & 0xFF]))
        f.flush()
        os.fsync(f.fileno())
    print(f"slot {args.slot}: CRC {stored:04X} -> {calc:04X}")


def cmd_slot(args):
    slot = build_slot(read_rom(args), args.pad)
    with open(args.out, "wb") as f:
        f.write(slot)
    stored, _ = slot_status(slot)
    print(f"{args.out}: 64 KByte slot, CRC {stored:04X}")


def cmd_extract(args):
    with open_image(args.image, False) as f:
        slot = read_slot(f, args.slot)
    stored, calc = slot_status(slot)
    with open(args.out, "wb") as o:
        o.write(slot[:args.size])
    print(f"slot {args.slot}: {args.size} bytes to {args.out} (CRC {'OK' if stored == calc else 'BAD'})")


def main():
    assert crc16_ccitt(b"123456789") == 0x29B1  # CRC-16/CCITT-FALSE check value

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check", help="list slots and CRC status")
    c.add_argument("image")
    c.add_argument("slot", type=int, nargs="?", help="only this slot")
    c.add_argument("-v", "--verbose", action="store_true", help="also list good slots")
    c.set_defaults(func=cmd_check)

    def rom_args(sp):
        sp.add_argument("rom", nargs="?", help="ROM file (normally 8 KByte: U1 U2 U5 U6)")
        sp.add_argument("--chips", nargs=4, metavar=("U1", "U2", "U5", "U6"),
                        help="four 2 KByte chip files instead of one ROM file")
        sp.add_argument("--pad", type=lambda s: int(s, 0), default=0x00,
                        help="padding byte after the ROM (default 0x00, as the stock card)")

    c = sub.add_parser("put", help="write a ROM into a slot with a new CRC")
    c.add_argument("image")
    c.add_argument("slot", type=int)
    rom_args(c)
    c.add_argument("--backup", metavar="FILE", help="save the old 64K slot here first")
    c.add_argument("--force", action="store_true", help="allow overwriting the end marker slot")
    c.set_defaults(func=cmd_put)

    c = sub.add_parser("fix", help="recompute the CRC of a slot in place")
    c.add_argument("image")
    c.add_argument("slot", type=int)
    c.set_defaults(func=cmd_fix)

    c = sub.add_parser("slot", help="make a standalone 64K slot file")
    rom_args(c)
    c.add_argument("out")
    c.set_defaults(func=cmd_slot)

    c = sub.add_parser("extract", help="copy the game out of a slot")
    c.add_argument("image")
    c.add_argument("slot", type=int)
    c.add_argument("out")
    c.add_argument("--size", type=lambda s: int(s, 0), default=GAME_SIZE)
    c.set_defaults(func=cmd_extract)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Validate Android vendor_boot images (header v3/v4).

  check_vendor_boot.py img.img [img2.img ...]
  check_vendor_boot.py --stock stock.img img.img     # also compare platform fragment
  check_vendor_boot.py --expect-platform-md5 MD5 img.img

Exit code 0 when every image is structurally valid, 1 otherwise.
Warnings (missing bootconfig, missing recovery fragment, small platform, ...)
do not fail the check; use --require-platform to make one of them fatal.

The AVB footer at the end of the partition is reported as well. A missing
footer is only a warning unless --require-avb is given, in which case it is
fatal: an image without footer cannot pass avb_slot_verify() on the device.
"""
import argparse
import hashlib
import struct
import sys
from pathlib import Path

import vendor_boot_lib as vbl


def check(path, stock_md5=None, expect_md5=None, require_platform=False, quiet=False,
          require_avb=False):
    problems = []
    warnings = []
    try:
        data = Path(path).read_bytes()
        img = vbl.parse(data)
    except (OSError, ValueError) as e:
        print(f"== {path}\nFAIL  {e}")
        return False

    print(f"== {path}")
    frag_total = sum(len(f["data"]) for f in img.fragments)
    print(f"header v{img.version} page_size {img.page_size} "
          f"vendor_ramdisk_size {img.ramdisk_size}B (fragments {frag_total}B) "
          f"dtb {img.dtb_size}B bootconfig {len(img.bootconfig)}B")
    if img.version == 4 and frag_total > img.ramdisk_size:
        problems.append("fragments overlap or exceed vendor_ramdisk_size")
    elif img.version == 4 and frag_total < img.ramdisk_size:
        warnings.append("vendor ramdisk has unused tail bytes")
    print(f"cmdline: {img.cmdline.decode(errors='replace')}")

    # The bootloader reads the load addresses from the header; an all-zero field
    # makes it jump to address 0 even when every segment is packed correctly.
    zero_addrs = [n for n, v in (("kernel_addr", img.kernel_addr),
                                 ("ramdisk_addr", img.ramdisk_addr),
                                 ("tags_addr", img.tags_addr)) if not v]
    if zero_addrs:
        problems.append("header load address is zero: " + ", ".join(zero_addrs))
    else:
        print(f"load addresses kernel {img.kernel_addr:#010x} "
              f"ramdisk {img.ramdisk_addr:#010x} tags {img.tags_addr:#010x}")

    # The bootloader runs avb_slot_verify() on vendor_boot; without the 64 byte
    # footer at the very end of the partition the verification fails and the
    # first stage ramdisk is never mounted (kernel panic, exitcode 0x7f00).
    tail = None
    try:
        tail = vbl.parse_avb_tail(data)
    except ValueError as e:
        problems.append(f"AVB footer/vbmeta is broken: {e}")
    if tail is None:
        msg = ("no AVB footer at the end of the partition (last 4 bytes "
               f"{data[-4:]!r}) -> avb_slot_verify fails, repack with --avb")
        (problems if require_avb else warnings).append(msg)
    else:
        print(f"avb      : {tail.describe()}")
        if tail.original_image_size > tail.vbmeta_offset:
            problems.append("AVB footer original_image_size > vbmeta_offset")
        if tail.vbmeta_offset != vbl.align(tail.original_image_size, img.page_size):
            warnings.append(f"vbmeta_offset {tail.vbmeta_offset} is not "
                            f"align(original_image_size, {img.page_size})")
        try:
            payload_tags = tail.payload_descriptors
        except ValueError as e:
            problems.append(f"AVB descriptors are malformed: {e}")
        else:
            if payload_tags:
                names = ", ".join(vbl.AVB_DESCRIPTOR_NAMES[t] for t in payload_tags)
                mismatched = []
                for desc, matches in tail.hash_check(data):
                    state = "matches" if matches else "does NOT match"
                    print(f"avb hash : image_size {desc['image_size']}B "
                          f"({desc['partition_name'] or '?'}) {state} the payload")
                    if not matches:
                        mismatched.append(desc)
                if mismatched:
                    warnings.append(
                        f"vbmeta has {names} descriptor(s) signed with the OEM key; "
                        "the descriptor covers the stock payload, not the repacked "
                        "one. The vbmeta signature is still the original one (that "
                        "is what the stock chain verifies); only a strict libavb "
                        "hash check would reject it. Keep the OEM vbmeta as-is.")
                else:
                    print(f"avb      : {names} descriptor(s) still match the payload")

    if img.version == 4:
        table_size, count, entry_size, bc_size = struct.unpack_from("<IIII", data, 2112)
        if count == 0:
            problems.append("fragment table is empty")
        if entry_size < vbl.ENTRY_SIZE:
            problems.append(f"fragment entry size {entry_size} < {vbl.ENTRY_SIZE}")
        if len(img.bootconfig) != bc_size:
            problems.append("bootconfig_size does not match parsed bootconfig")
        if not img.bootconfig:
            problems.append("bootconfig is empty (androidboot.hardware lost -> ro.hardware unset)")
        elif b"androidboot.hardware" not in img.bootconfig:
            if b"=" not in img.bootconfig:
                problems.append("bootconfig looks like a file path, not key=value params: "
                                + img.bootconfig.decode(errors="replace").strip())
            else:
                problems.append("bootconfig has no androidboot.hardware")
        if b"bootconfig" not in img.cmdline:
            warnings.append("cmdline has no 'bootconfig' token")

        expected_off = 0
        for i, frag in enumerate(img.fragments):
            if frag.get("offset") != expected_off:
                warnings.append(f"fragment {i} offset {frag.get('offset')} != {expected_off} "
                                "(gaps/overlaps are unusual but legal)")
            expected_off = max(expected_off, (frag.get("offset") or 0) + len(frag["data"]))
    else:
        warnings.append("header v3: no fragment table, recovery cannot ride in vendor_boot")

    for frag in img.fragments:
        print(f"fragment type={frag['type']}({vbl.TYPE_NAMES.get(frag['type'], '?')}) "
              f"name={frag['name'] or '-'} size={len(frag['data'])}B "
              f"md5={hashlib.md5(frag['data']).hexdigest()}")

    platforms = [f for f in img.fragments if f["type"] == 1]
    if not platforms:
        msg = "no platform fragment"
        (problems if require_platform else warnings).append(msg)
    else:
        if max(len(f["data"]) for f in platforms) <= 8:
            warnings.append("platform fragment is an empty lz4 frame")
        elif max(len(f["data"]) for f in platforms) < 1024 * 1024:
            warnings.append("platform fragment is smaller than 1 MiB")

    if img.version == 4 and not any(f["type"] == 2 for f in img.fragments):
        warnings.append("no recovery fragment (recovery mode will use platform)")

    if stock_md5 and platforms and hashlib.md5(platforms[0]["data"]).hexdigest() != stock_md5:
        problems.append(f"platform md5 {hashlib.md5(platforms[0]['data']).hexdigest()} "
                        f"!= stock {stock_md5}")
    if expect_md5 and platforms and hashlib.md5(platforms[0]["data"]).hexdigest() != expect_md5:
        problems.append(f"platform md5 {hashlib.md5(platforms[0]['data']).hexdigest()} "
                        f"!= expected {expect_md5}")

    if not quiet:
        for w in warnings:
            print(f"WARN  {w}")
    for p in problems:
        print(f"FAIL  {p}")
    ok = not problems
    print("RESULT:", "OK" if ok else "FAILED")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("images", nargs="+")
    ap.add_argument("--stock", help="stock image; compare its platform fragment with each image")
    ap.add_argument("--expect-platform-md5", help="required md5 of the platform fragment")
    ap.add_argument("--require-platform", action="store_true",
                    help="treat a missing platform fragment as an error")
    ap.add_argument("--quiet", action="store_true", help="do not print warnings")
    ap.add_argument("--require-avb", action="store_true",
                    help="treat a missing AVB footer as an error (use it for images "
                         "that must boot on a device running avb_slot_verify)")
    a = ap.parse_args()

    stock_md5 = None
    if a.stock:
        try:
            stock_md5 = vbl.platform_digest(Path(a.stock).read_bytes())
        except (OSError, ValueError) as e:
            sys.exit(f"{a.stock}: {e}")
        if stock_md5 is None:
            sys.exit(f"{a.stock}: no platform fragment")

    results = [check(p, stock_md5, a.expect_platform_md5, a.require_platform, a.quiet,
                     a.require_avb)
               for p in a.images]
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()

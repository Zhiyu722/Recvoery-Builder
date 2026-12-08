#!/usr/bin/env python3
"""Strip AVB keywords from first_stage_ramdisk fstab files of an unpacked ramdisk.

X5P B11: every fstab.* under first_stage_ramdisk carried "avb=vbmeta_*" and
"avb_keys=..." tokens. fs_mgr/libavb in first stage is strict: the logical
partitions then get verified against OEM keys, and first stage mount fails
when the image was modified (TWRP) instead of reporting a clean error.

The stock A8 vendor_boot carries these tokens in the *_go / 1h10 / 4h10 /
6h10 / h280 / ums9620 fstab files (and in some of them for the non-go
variants too), so the port patches them at repack time instead of relying on
which file is selected.

Usage: strip_fs_avb.py <ramdisk-root-dir> [--check]
Exit 0 = nothing left to strip (or --check and clean), 1 = tokens found with
--check / changed files listed on stdout.
"""
import glob
import os
import re
import sys

PATTERNS = [
    re.compile(r",avb_keys=[^,\s]*"),
    re.compile(r",avb=[^,\s]*"),
]


def strip_file(path):
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as fh:
        src = fh.read()
    out = src
    for pat in PATTERNS:
        out = pat.sub("", out)
    if out == src:
        return False
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as fh:
        fh.write(out)
    return True


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    root = argv[1]
    check = "--check" in argv[2:]
    fsdir = os.path.join(root, "first_stage_ramdisk")
    if not os.path.isdir(fsdir):
        fsdir = root
    files = sorted(glob.glob(os.path.join(fsdir, "fstab.*")))
    if not files:
        print(f"strip_fs_avb: no fstab.* under {fsdir}", file=sys.stderr)
        return 2

    hit = []
    changed = []
    for path in files:
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as fh:
            for lineno, line in enumerate(fh, 1):
                if "avb=" in line or "avb_keys=" in line:
                    hit.append((path, lineno, line.strip()))
        if not check and strip_file(path):
            changed.append(path)

    for path, lineno, line in hit:
        print(f"{path}:{lineno}: {line}")
    if not hit:
        print(f"strip_fs_avb: clean ({len(files)} fstab files)")
        return 0
    if check:
        print(f"strip_fs_avb: {len(hit)} line(s) still contain avb= tokens")
        return 1
    print(f"strip_fs_avb: patched {len(changed)} file(s) ({len(hit)} line(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
#!/usr/bin/env bash
# repack_vendor_boot.sh — make a built vendor_boot image bootable on any device.
#
#   bash tools/repack_vendor_boot.sh <built vendor_boot.img> [ramdisk_dir]
#
# The AOSP build often emits a useless platform fragment (an empty lz4 frame) or a
# dual-fragment image that some bootloaders cannot consume. This script rebuilds
# the image from a template and lets you choose the layout:
#
#   MODE=auto    keep if platform is already populated; otherwise dual only when
#                the stock image is v4, has a platform fragment and more than one
#                fragment (bootloader already handles a fragment table); else single
#   MODE=dual    platform = stock platform, recovery = built recovery fragment
#   MODE=single  platform = built recovery fragment (or ramdisk_dir), one fragment
#   MODE=keep    leave the built image untouched (verify only)
#
# Environment:
#   STOCK_VENDOR_BOOT   stock vendor_boot image (default: auto-discover)
#   DEVICE_TREE         device tree checkout; used for prebuilt/ and BoardConfig.mk
#   MODE                auto (default) | dual | single | keep
#   PAD_TO              auto (default) | <bytes> | 0. auto reads
#                       BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE from BoardConfig.mk
#   PERMISSIVE=1        append androidboot.selinux=permissive
#   TWRP_FASTBOOT_CMDLINE=1  append twrpfastboot=1 so TWRP can enter fastbootd
#                       when the bootloader boots recovery with
#                       androidboot.force_normal_boot=1 (default 1, set 0 to skip)
#   USE_BUNDLED_STOCK=1 allow falling back to prebuilt/vendor_boot_stock.img in
#                       this repo (that file is only an example for one device)
#   AVB=1               append the AVB footer + embedded vbmeta (default 1, needs
#                       a stock/AVB_TEMPLATE image and a partition size; AVB=0
#                       restores the old structural-only pack)
#   AVB_TEMPLATE        image the footer/vbmeta is lifted from (default: STOCK)
#   PARTITION_SIZE      vendor_boot partition size in bytes (default: PAD_TO)
#
# Options (may be mixed with the two positional arguments):
#   --avb | --no-avb    force the AVB footer on/off
#   --avb-template IMG  image whose AVB footer/vbmeta is reused
#   --partition-size N  vendor_boot partition size used by the footer
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
BUILT="${1:?usage: repack_vendor_boot.sh <vendor_boot.img> [ramdisk_dir]}"
REC_ROOT="${2:-}"
MODE="${MODE:-auto}"
PAD_TO="${PAD_TO:-auto}"
STOCK="${STOCK_VENDOR_BOOT:-}"
DEVICE_TREE="${DEVICE_TREE:-}"
AVB="${AVB:-1}"
AVB_TEMPLATE="${AVB_TEMPLATE:-}"
PARTITION_SIZE="${PARTITION_SIZE:-}"

# BOARD_BOOTCONFIG is a key=value list, but a device tree that points it at a
# file makes the build embed the *path* as the bootconfig section. Recover from
# that by reusing the device tree's prebuilt/bootconfig when it is available.
BC_FILE=""
if [ -n "$DEVICE_TREE" ] && [ -f "$DEVICE_TREE/prebuilt/bootconfig" ]; then
  BC_FILE="$DEVICE_TREE/prebuilt/bootconfig"
elif [ -f "$ROOT/prebuilt/bootconfig" ]; then
  BC_FILE="$ROOT/prebuilt/bootconfig"
fi

# options may follow the two positional arguments
shift $(( $# > 2 ? 2 : $# ))
while [ $# -gt 0 ]; do
  case "$1" in
    --avb) AVB=1 ;;
    --no-avb) AVB=0 ;;
    --avb-template) AVB_TEMPLATE="${2:?--avb-template needs an image path}"; shift ;;
    --partition-size) PARTITION_SIZE="${2:?--partition-size needs a size}"; shift ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done

[ -f "$BUILT" ] || { echo "missing built image: $BUILT" >&2; exit 1; }

# ---- locate a stock image ---------------------------------------------------
find_stock() {
  [ -n "$STOCK" ] && { echo "$STOCK"; return; }
  if [ -n "$DEVICE_TREE" ]; then
    for p in "$DEVICE_TREE/prebuilt/vendor_boot_stock.img" \
             "$DEVICE_TREE/prebuilt/vendor_boot.img" \
             "$DEVICE_TREE/prebuilt/vb.img"; do
      [ -f "$p" ] && { echo "$p"; return; }
    done
  fi
  if [ "${USE_BUNDLED_STOCK:-0}" = "1" ] && [ -f "$ROOT/prebuilt/vendor_boot_stock.img" ]; then
    echo "$ROOT/prebuilt/vendor_boot_stock.img"
    return
  fi
}

STOCK=$(find_stock || true)
STOCK_VERSION=0
STOCK_FRAGMENTS=0
STOCK_HAS_PLATFORM=0
if [ -n "$STOCK" ]; then
  [ -f "$STOCK" ] || { echo "stock image not found: $STOCK" >&2; exit 1; }
  STOCK_META=$(python3 - "$STOCK" "$ROOT/tools" <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
import vendor_boot_lib as vbl
img = vbl.parse(open(sys.argv[1], "rb").read())
print(img.version, len(img.fragments), int(any(f["type"] == 1 for f in img.fragments)))
PY
  ) || { echo "cannot parse stock image: $STOCK" >&2; exit 1; }
  read -r STOCK_VERSION STOCK_FRAGMENTS STOCK_HAS_PLATFORM <<< "$STOCK_META"
  echo "== stock vendor_boot: $STOCK (header v$STOCK_VERSION, $STOCK_FRAGMENTS fragment(s))"
else
  echo "== no stock vendor_boot (dual mode and platform comparison disabled)"
fi

# ---- resolve padding --------------------------------------------------------
if [ "$PAD_TO" = "auto" ]; then
  PAD_TO=0
  BOARD_CONFIG=""
  if [ -n "$DEVICE_TREE" ] && [ -f "$DEVICE_TREE/BoardConfig.mk" ]; then
    BOARD_CONFIG="$DEVICE_TREE/BoardConfig.mk"
  else
    BOARD_CONFIG=$(find "$ROOT" -maxdepth 4 -name BoardConfig.mk -print -quit 2>/dev/null || true)
  fi
  if [ -n "$BOARD_CONFIG" ]; then
    PAD_TO=$(grep -E '^[[:space:]]*BOARD_VENDOR_BOOTIMAGE_PARTITION_SIZE[[:space:]]*:?=' "$BOARD_CONFIG" \
      | head -n1 | grep -oE '[0-9]+' | head -n1 || true)
    [ -n "$PAD_TO" ] && echo "== pad to $PAD_TO B (from $BOARD_CONFIG)" \
                     || PAD_TO=0
  fi
  [ "$PAD_TO" = "0" ] && echo "== no padding target found; output keeps its natural size"
fi

# ---- resolve the AVB footer --------------------------------------------------
# Without a footer at the end of the partition avb_slot_verify() fails and the
# bootloader never mounts the vendor ramdisk (kernel panic, exitcode 0x7f00).
AVB_ON=0
AVB_ARGS=()
if [ "$AVB" != "0" ]; then
  [ -z "$AVB_TEMPLATE" ] && AVB_TEMPLATE="$STOCK"
  [ -n "$AVB_TEMPLATE" ] || {
    echo "AVB=1 needs AVB_TEMPLATE or STOCK_VENDOR_BOOT (an image that carries a footer)" >&2
    echo "      set AVB=0 to pack without the footer (image will not pass avb_slot_verify)" >&2
    exit 1
  }
  [ -f "$AVB_TEMPLATE" ] || { echo "AVB template not found: $AVB_TEMPLATE" >&2; exit 1; }
  [ -z "$PARTITION_SIZE" ] && PARTITION_SIZE="$PAD_TO"
  case "$PARTITION_SIZE" in
    ""|0)
      echo "AVB=1 needs PARTITION_SIZE (or a PAD_TO from BoardConfig.mk);" >&2
      echo "  e.g. PARTITION_SIZE=104857600" >&2
      exit 1
      ;;
  esac
  AVB_ON=1
  AVB_ARGS=(--avb --avb-template "$AVB_TEMPLATE" --partition-size "$PARTITION_SIZE")
  echo "== AVB footer enabled (vbmeta+footer from $AVB_TEMPLATE, partition $PARTITION_SIZE B)"
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# A v4 bootconfig without androidboot.hardware (typically a bare path) leaves
# ro.hardware unset and the first stage init cannot mount anything.
needs_bootconfig_fix() {
  python3 - "$1" "$ROOT/tools" <<'PY'
import sys
sys.path.insert(0, sys.argv[2])
import vendor_boot_lib as vbl
img = vbl.parse(open(sys.argv[1], "rb").read())
bc = img.bootconfig
sys.exit(0 if img.version == 4 and b"androidboot.hardware" not in bc else 1)
PY
}

BC_ARGS=()
set_bootconfig_args() {
  BC_ARGS=()
  needs_bootconfig_fix "$1" || return 0
  if [ -n "$BC_FILE" ]; then
    BC_ARGS=(--bootconfig-file "$BC_FILE")
    echo "== template bootconfig lacks androidboot.hardware; using $BC_FILE" >&2
  else
    echo "== WARNING: template bootconfig lacks androidboot.hardware and no prebuilt/bootconfig was found" >&2
  fi
}

# ---- find the built recovery fragment ---------------------------------------
RECOVERY_LZ4=""
if python3 "$ROOT/tools/extract_fragment.py" "$BUILT" --type 2 --out "$WORK/recovery.lz4" \
     >/dev/null 2>&1; then
  RECOVERY_LZ4="$WORK/recovery.lz4"
  echo "== built image has a recovery fragment ($(stat -c%s "$RECOVERY_LZ4")B)"
fi

PLATFORM_SIZE=$(python3 "$ROOT/tools/extract_fragment.py" "$BUILT" --type 1 --out "$WORK/platform.lz4" \
  >/dev/null 2>&1 && stat -c%s "$WORK/platform.lz4" || echo 0)
[ "$PLATFORM_SIZE" -le 8 ] && PLATFORM_SIZE=0

# first_stage_ramdisk fstab files of Unisoc stock images carry avb=/avb_keys=
# tokens; first stage fs_mgr then verifies the logical partitions against OEM
# keys and mount fails on a modified (TWRP) super. Strip them before packing.
# FSTAB_STRIP=0 disables, FSTAB_STRIP_HOST=1 also patches the host copy.
# Works on a private copy inside $WORK unless FSTAB_STRIP_HOST=1, so a dry
# run never rewrites the ramdisk tree the caller passed in.
HOST_STRIP_NOTE=""
strip_first_stage() {
  [ "${FSTAB_STRIP:-1}" = "1" ] || return 0
  [ -n "$REC_ROOT" ] && [ -d "$REC_ROOT/first_stage_ramdisk" ] || return 0
  [ -f "$ROOT/tools/strip_fs_avb.py" ] || { echo "== strip_fs_avb: tools/strip_fs_avb.py missing, first_stage fstab left as-is" >&2; return 0; }
  if [ "${FSTAB_STRIP_HOST:-0}" = "1" ]; then
    TARGET="$REC_ROOT"
    HOST_STRIP_NOTE="(host tree $REC_ROOT patched in place)"
  else
    [ -d "$WORK/fs_strip" ] || { mkdir -p "$WORK/fs_strip"; cp -a "$REC_ROOT" "$WORK/fs_strip/root"; }
    TARGET="$WORK/fs_strip/root"
    HOST_STRIP_NOTE="(private copy; set FSTAB_STRIP_HOST=1 to patch $REC_ROOT)"
  fi
  python3 "$ROOT/tools/strip_fs_avb.py" "$TARGET" | tail -1
  echo "== strip_fs_avb: $HOST_STRIP_NOTE"
}

pack_dir() {
  [ -n "$REC_ROOT" ] && [ -d "$REC_ROOT" ] || return 1
  strip_first_stage
  PACK_ROOT="$REC_ROOT"
  [ -d "$WORK/fs_strip/root" ] && PACK_ROOT="$WORK/fs_strip/root"
  ( cd "$PACK_ROOT" && find . | cpio -o -H newc --quiet | lz4 -l -12 -f - "$WORK/from_dir.lz4" -q )
}

if [ "$MODE" = "auto" ]; then
  if [ -n "$RECOVERY_LZ4" ]; then
    if [ -n "$STOCK" ] && [ "$STOCK_HAS_PLATFORM" = 1 ]; then
      MODE=dual
      echo "== auto: stock provides a platform fragment -> dual"
    else
      MODE=single
      echo "== auto: stock is missing, v3, or single-fragment -> single"
    fi
  elif [ "$PLATFORM_SIZE" -gt 0 ]; then
    MODE=keep
  elif pack_dir; then
    MODE=single
  else
    echo "cannot determine a layout: no recovery fragment, platform is empty, no ramdisk_dir" >&2
    exit 1
  fi
  echo "== MODE=auto -> $MODE"
fi

# ---- rebuild ----------------------------------------------------------------
TEMPLATE="$BUILT"
[ -n "$STOCK" ] && TEMPLATE="$STOCK"
PAD_ARGS=(--pad-to "$PAD_TO")
PERM_ARGS=()
[ "${PERMISSIVE:-0}" = "1" ] && PERM_ARGS=(--selinux-permissive)
FB_ARGS=()
[ "${TWRP_FASTBOOT_CMDLINE:-1}" = "1" ] && FB_ARGS=(--append-cmdline twrpfastboot=1)

# keep cannot survive AVB=1: the image has to be rewritten to gain the footer,
# so it is rebuilt in place with its own fragments (avbkeep).
if [ "$AVB_ON" = "1" ] && [ "$MODE" = "keep" ]; then
  MODE=avbkeep
  echo "== AVB=1 -> keep becomes avbkeep (image is rebuilt so the footer is written)"
fi

case "$MODE" in
  keep)
    echo "== keeping the built image as-is (platform fragment already populated)"
    python3 "$ROOT/tools/check_vendor_boot.py" "$BUILT"
    exit 0
    ;;
  avbkeep)
    set_bootconfig_args "$BUILT"
    python3 "$ROOT/tools/make_vendor_boot.py" \
      --template "$BUILT" \
      --out "$WORK/vendor_boot_fixed.img" "${PAD_ARGS[@]}" "${PERM_ARGS[@]}" "${AVB_ARGS[@]}" "${FB_ARGS[@]}" "${BC_ARGS[@]}"
    ;;
  dual)
    [ -n "$STOCK" ] || { echo "MODE=dual needs STOCK_VENDOR_BOOT" >&2; exit 1; }
    if [ -z "$RECOVERY_LZ4" ]; then
      if ! pack_dir; then
        echo "MODE=dual needs a recovery fragment or ramdisk_dir" >&2; exit 1
      fi
      RECOVERY_LZ4="$WORK/from_dir.lz4"
    fi
    python3 "$ROOT/tools/make_vendor_boot.py" \
      --template "$STOCK" --recovery-lz4 "$RECOVERY_LZ4" \
      --out "$WORK/vendor_boot_fixed.img" "${PAD_ARGS[@]}" "${PERM_ARGS[@]}" "${AVB_ARGS[@]}" "${FB_ARGS[@]}"
    ;;
  single)
    if [ -n "$RECOVERY_LZ4" ]; then
      RAMDISK="$RECOVERY_LZ4"
    elif [ "$PLATFORM_SIZE" -gt 0 ]; then
      RAMDISK="$WORK/platform.lz4"
    elif pack_dir; then
      RAMDISK="$WORK/from_dir.lz4"
    else
      echo "MODE=single needs a recovery/platform fragment or ramdisk_dir" >&2; exit 1
    fi
    set_bootconfig_args "$TEMPLATE"
    python3 "$ROOT/tools/make_vendor_boot.py" \
      --template "$TEMPLATE" --ramdisk-lz4 "$RAMDISK" \
      --out "$WORK/vendor_boot_fixed.img" "${PAD_ARGS[@]}" "${PERM_ARGS[@]}" "${AVB_ARGS[@]}" "${FB_ARGS[@]}" "${BC_ARGS[@]}"
    ;;
  *)
    echo "unknown MODE=$MODE (auto|dual|single|keep)" >&2; exit 1
    ;;
esac

echo "== verify =="
CHECK_ARGS=()
[ "$AVB_ON" = "1" ] && CHECK_ARGS=(--require-avb)
if [ "$MODE" = "dual" ] && [ -n "$STOCK" ]; then
  python3 "$ROOT/tools/check_vendor_boot.py" --stock "$STOCK" "${CHECK_ARGS[@]}" "$WORK/vendor_boot_fixed.img"
elif [ "$MODE" = "single" ]; then
  python3 "$ROOT/tools/check_vendor_boot.py" --require-platform \
    --expect-platform-md5 "$(md5sum "$RAMDISK" | cut -d' ' -f1)" "${CHECK_ARGS[@]}" "$WORK/vendor_boot_fixed.img"
else
  python3 "$ROOT/tools/check_vendor_boot.py" --require-platform "${CHECK_ARGS[@]}" "$WORK/vendor_boot_fixed.img"
fi

[ -f "$BUILT.orig" ] || cp -f "$BUILT" "$BUILT.orig"
cp -f "$WORK/vendor_boot_fixed.img" "$BUILT"
echo "done: $BUILT (backup: $BUILT.orig)"
md5sum "$BUILT"

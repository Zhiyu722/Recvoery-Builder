"""Shared helpers for Android vendor_boot images (header v3 / v4).

Only standard AOSP layout is assumed:

  v3: header | vendor_ramdisk | dtb
  v4: header | fragments... | dtb | fragment table | bootconfig

Nothing in this module is device specific.
"""
import hashlib
import struct
from pathlib import Path

MAGIC = b"VNDRBOOT"
TYPE_NAMES = {0: "none", 1: "platform", 2: "recovery", 3: "dlkm"}
NAME_TYPES = {v: k for k, v in TYPE_NAMES.items()}
ENTRY_SIZE = 108  # vendor_ramdisk_table_entry_v4
NAME_SIZE = 32
BOARD_ID_SIZE = 64

# Fixed header field offsets (common layout of vendor_boot v3/v4)
KERNEL_ADDR_OFF = 16
RAMDISK_ADDR_OFF = 20
TAGS_ADDR_OFF = 2076
NAME_OFF = 2080
NAME_LEN = 16

# OEM measured default load addresses, filled back when the template header holds zeros
DEFAULT_KERNEL_ADDR = 0x00008000
DEFAULT_RAMDISK_ADDR = 0x05400000
DEFAULT_TAGS_ADDR = 0x00000100

# ---- AVB (libavb avb_footer.h) ---------------------------------------------
# The bootloader only looks at the last 64 bytes of the vendor_boot partition.
# Without an AVB footer avb_slot_verify() fails and the first stage ramdisk is
# never mounted, so every repacked image must carry footer + embedded vbmeta.
AVB_FOOTER_MAGIC = b"AVBf"
AVB_FOOTER_SIZE = 64
AVB_VBMETA_MAGIC = b"AVB0"
AVB_PAGE_SIZE = 4096
# avb_descriptor.h: 0 property, 1 hashtree, 2 hash, 3 kernel_cmdline, 4 chain
AVB_DESCRIPTOR_NAMES = {0: "property", 1: "hashtree", 2: "hash",
                        3: "kernel_cmdline", 4: "chain_partition"}
AVB_PAYLOAD_DESCRIPTOR_TAGS = (1, 2)  # these hash the payload itself


def align(x, page_size):
    return (x + page_size - 1) // page_size * page_size


def type_id(value):
    if isinstance(value, int):
        return value
    try:
        return int(value, 0)
    except (TypeError, ValueError):
        pass
    key = str(value).lower()
    if key in NAME_TYPES:
        return NAME_TYPES[key]
    raise ValueError(f"unknown fragment type: {value!r}")


class AvbTail:
    """AVB footer plus the embedded vbmeta, lifted from a known-good image.

    AvbFooter is little more than this (avb_footer.h), all integers big endian::

        uint8  magic[4];             /* "AVBf" */
        uint32 version_major;
        uint32 version_minor;
        uint64 original_image_size;  /* payload size, vbmeta/footer excluded */
        uint64 vbmeta_offset;        /* where the embedded vbmeta starts */
        uint64 vbmeta_size;
        uint8  reserved[28];         /* kept byte for byte from the template */

    The embedded vbmeta is normally signed with the OEM key and chained from
    vbmeta_a (chain_partition descriptor).  That signature covers the vbmeta
    header and auxiliary block, not the image payload, so the vbmeta can be
    copied byte for byte to the new offset.  A hash descriptor still records
    the stock payload size/digest: after a repack it no longer matches, which
    is expected when the bootloader verifies the vbmeta signature/chain only
    (stock SPRD images do exactly this).  hash_check() reports that mismatch.
    """

    def __init__(self, version_major=1, version_minor=0, vbmeta=b"",
                 original_image_size=0, vbmeta_offset=0, vbmeta_size=0,
                 reserved=b"\x00" * 28, source=""):
        self.version_major = version_major
        self.version_minor = version_minor
        self.vbmeta = bytes(vbmeta)
        self.original_image_size = original_image_size
        self.vbmeta_offset = vbmeta_offset
        self.vbmeta_size = vbmeta_size or len(self.vbmeta)
        self.reserved = (bytes(reserved) + b"\x00" * 28)[:28]
        self.source = source

    @property
    def auth_size(self):
        """authentication_data_block_size (signature), offset 12."""
        if len(self.vbmeta) < 20:
            return 0
        return struct.unpack_from(">Q", self.vbmeta, 12)[0]

    @property
    def algorithm(self):
        """algorithm_type, offset 28 (1 = RSA2048, 2 = RSA4096, ...)."""
        if len(self.vbmeta) < 32:
            return 0
        return struct.unpack_from(">I", self.vbmeta, 28)[0]

    @property
    def signed(self):
        return self.auth_size > 0

    @property
    def descriptors_offset(self):
        """descriptors_offset, offset 96."""
        if len(self.vbmeta) < 104:
            return 0
        return struct.unpack_from(">Q", self.vbmeta, 96)[0]

    @property
    def descriptors_size(self):
        """descriptors_size, offset 104 (offset 96 is descriptors_offset)."""
        if len(self.vbmeta) < 112:
            return 0
        return struct.unpack_from(">Q", self.vbmeta, 104)[0]

    @property
    def descriptors_base(self):
        """Descriptors live at the start of the auxiliary block + offset.

        AvbVBMetaImageHeader is 256 bytes, the authentication block follows
        it, then the auxiliary block; descriptors_offset is relative to the
        auxiliary block (same convention as public_key_offset).
        """
        return 256 + self.auth_size + self.descriptors_offset

    @property
    def descriptors(self):
        """Parse the descriptor area into [(tag, total_size)]."""
        found = []
        start = self.descriptors_base
        end = start + self.descriptors_size
        if end > len(self.vbmeta):
            raise ValueError(f"descriptor area {start}+{self.descriptors_size} "
                             f"exceeds the vbmeta ({len(self.vbmeta)}B)")
        off = start
        while off + 16 <= end:
            tag, following = struct.unpack_from(">QQ", self.vbmeta, off)
            total = 16 + following
            if total < 16 or off + total > end:
                raise ValueError(
                    f"vbmeta descriptor at {off} overruns its area "
                    f"({following} bytes following, {end - off} available)")
            found.append((tag, total))
            off += total
        if off != end:
            raise ValueError(f"vbmeta descriptor area has {end - off} trailing bytes")
        return found

    @property
    def payload_descriptors(self):
        """Tags that hash the payload itself (reusing them breaks the image)."""
        return [tag for tag, _ in self.descriptors
                if tag in AVB_PAYLOAD_DESCRIPTOR_TAGS]

    @property
    def hash_descriptors(self):
        """Parsed hash descriptors (tag 2): image_size, salt, digest, name."""
        out = []
        off = self.descriptors_base
        for tag, total in self.descriptors:
            if tag == 2 and total >= 200:
                image_size = struct.unpack_from(">Q", self.vbmeta, off + 16)[0]
                algorithm = self.vbmeta[off + 24:off + 56].rstrip(b"\x00").decode(
                    "ascii", "replace")
                name_len = struct.unpack_from(">I", self.vbmeta, off + 56)[0]
                salt_len = struct.unpack_from(">I", self.vbmeta, off + 60)[0]
                digest_len = struct.unpack_from(">I", self.vbmeta, off + 64)[0]
                name = self.vbmeta[off + 132:off + 132 + name_len].decode("utf-8", "replace")
                s_off = off + 132 + name_len
                salt = self.vbmeta[s_off:s_off + salt_len]
                digest = self.vbmeta[s_off + salt_len:s_off + salt_len + digest_len]
                out.append({
                    "image_size": image_size,
                    "algorithm": algorithm,
                    "salt": salt,
                    "digest": digest,
                    "partition_name": name,
                })
            off += total
        return out

    def hash_check(self, payload):
        """Return [(descriptor, matches)] for every hash descriptor."""
        payload = bytes(payload)
        result = []
        for desc in self.hash_descriptors:
            data = payload[:desc["image_size"]]
            if desc["algorithm"] == "sha256":
                digest = hashlib.sha256(desc["salt"] + data).digest()
            elif desc["algorithm"] == "sha512":
                digest = hashlib.sha512(desc["salt"] + data).digest()
            else:
                digest = b""
            result.append((desc, digest == desc["digest"]))
        return result

    def describe(self):
        names = ", ".join(AVB_DESCRIPTOR_NAMES.get(tag, f"tag {tag}")
                          for tag, _ in self.descriptors) or "none"
        return (f"AVB footer v{self.version_major}.{self.version_minor} "
                f"original_image_size {self.original_image_size}B "
                f"vbmeta {self.vbmeta_size}B @ {self.vbmeta_offset}B "
                f"signed {'yes' if self.signed else 'no'} "
                f"({self.auth_size}B auth, algorithm {self.algorithm}) "
                f"descriptors {self.descriptors_size}B [{names}]")

    def __repr__(self):
        return f"<AvbTail {self.describe()} from {self.source or '?'}>"


def parse_avb_tail(data, partition_size=None):
    """Return the AvbTail of an image, or None when it carries no AVB footer.

    ``partition_size`` is only a hint: it lets a caller look at the tail of a
    partition-sized buffer. The footer is always the last 64 bytes.
    """
    size = min(len(data), partition_size) if partition_size else len(data)
    if size < AVB_FOOTER_SIZE + 16:
        return None
    footer = bytes(data[size - AVB_FOOTER_SIZE:size])
    if footer[:4] != AVB_FOOTER_MAGIC:
        return None
    version_major, version_minor = struct.unpack_from(">II", footer, 4)
    original_image_size, vbmeta_offset, vbmeta_size = struct.unpack_from(">QQQ", footer, 12)
    if vbmeta_size == 0:
        raise ValueError("AVB footer has vbmeta_size 0")
    if vbmeta_offset + vbmeta_size > size:
        raise ValueError(f"AVB footer points outside the partition "
                         f"(vbmeta {vbmeta_offset}+{vbmeta_size} > {size})")
    vbmeta = bytes(data[vbmeta_offset:vbmeta_offset + vbmeta_size])
    if vbmeta[:4] != AVB_VBMETA_MAGIC:
        raise ValueError(f"vbmeta at {vbmeta_offset} has magic {vbmeta[:4]!r}, expected AVB0")
    return AvbTail(version_major, version_minor, vbmeta, original_image_size,
                   vbmeta_offset, vbmeta_size, footer[36:64])


def load_avb_tail(path, partition_size=None):
    """Read an AVB template image (normally the stock vendor_boot) and lift its tail."""
    data = Path(path).read_bytes() if isinstance(path, (str, Path)) else bytes(path)
    tail = parse_avb_tail(data, partition_size)
    if tail is None:
        raise ValueError(f"{path}: no AVB footer at the end of the image "
                         f"(last 4 bytes {data[-4:]!r})")
    tail.source = str(path)
    return tail


def pack_avb_footer(original_image_size, vbmeta_offset, vbmeta_size,
                    version_major=1, version_minor=0, reserved=b"\x00" * 28):
    """Serialise a 64 byte AvbFooter."""
    return (AVB_FOOTER_MAGIC
            + struct.pack(">II", version_major, version_minor)
            + struct.pack(">QQQ", original_image_size, vbmeta_offset, vbmeta_size)
            + (bytes(reserved) + b"\x00" * 28)[:28])


def apply_avb_tail(payload, tail, partition_size, page_size=AVB_PAGE_SIZE):
    """Append embedded vbmeta + AVB footer to ``payload`` and pad to the partition.

    Layout written::

        [ payload ][ zero pad to align(len(payload), page_size) ][ vbmeta ][ zero ][ footer 64B ]
        0                                                      ^ vbmeta_offset        ^ partition_size-64

    Returns ``(image_bytes, vbmeta_offset)``.
    """
    if not partition_size or partition_size <= 0:
        raise ValueError("AVB tail needs a positive partition size")
    if len(tail.vbmeta) != tail.vbmeta_size:
        raise ValueError(f"vbmeta size mismatch: {len(tail.vbmeta)}B in hand, "
                         f"footer says {tail.vbmeta_size}B")
    payload = bytes(payload)
    vbmeta_offset = align(len(payload), page_size)
    needed = vbmeta_offset + tail.vbmeta_size + AVB_FOOTER_SIZE
    if needed > partition_size:
        raise ValueError(f"payload {len(payload)}B + vbmeta {tail.vbmeta_size}B + footer "
                         f"needs {needed}B, partition is only {partition_size}B")
    out = bytearray(payload)
    out += b"\x00" * (vbmeta_offset - len(out))
    out += tail.vbmeta
    out += b"\x00" * (partition_size - AVB_FOOTER_SIZE - len(out))
    out += pack_avb_footer(len(payload), vbmeta_offset, tail.vbmeta_size,
                           tail.version_major, tail.version_minor, tail.reserved)
    if len(out) != partition_size:
        raise ValueError(f"internal error: built {len(out)}B, expected {partition_size}B")
    return bytes(out), vbmeta_offset


class Image:
    def __init__(self):
        self.version = 0
        self.page_size = 4096
        self.header_size = 2128
        self.kernel_addr = 0
        self.ramdisk_addr = 0
        self.tags_addr = 0
        self.name = b""
        self.dtb_size = 0
        self.dtb_addr = 0
        self.cmdline = b""
        self.ramdisk_size = 0
        self.bootconfig = b""
        self.fragments = []  # dict(type, name, board_id, data)
        self.dtb = b""
        self.raw_header = b""  # Raw template header bytes; build() uses them as the base header


def parse(data):
    if len(data) < 2112 or data[:8] != MAGIC:
        raise ValueError("not a vendor_boot image (bad magic or too short)")

    img = Image()
    img.version, img.page_size = struct.unpack_from("<II", data, 8)
    if img.version not in (3, 4):
        raise ValueError(f"unsupported vendor_boot header version {img.version}")
    if img.page_size < 2048 or img.page_size & (img.page_size - 1):
        raise ValueError(f"invalid page size {img.page_size}")

    ps = img.page_size
    img.header_size, img.dtb_size = struct.unpack_from("<II", data, 2096)
    img.dtb_addr = struct.unpack_from("<Q", data, 2104)[0]
    img.cmdline = data[28:2076].split(b"\x00")[0]
    ramdisk_size = img.ramdisk_size = struct.unpack_from("<I", data, 24)[0]

    min_header = 2112 if img.version == 3 else 2128
    if img.header_size < min_header:
        raise ValueError(f"header_size {img.header_size} < {min_header}")
    if img.header_size > len(data):
        raise ValueError("header_size beyond end of file")

    # Keep the raw template header and parse load addresses / name so build() inherits them
    img.raw_header = bytes(data[:img.header_size])
    img.kernel_addr, img.ramdisk_addr = struct.unpack_from(
        "<II", data, KERNEL_ADDR_OFF)
    img.tags_addr = struct.unpack_from("<I", data, TAGS_ADDR_OFF)[0]
    img.name = data[NAME_OFF:NAME_OFF + NAME_LEN].split(b"\x00")[0]

    rd_off = align(img.header_size, ps)
    if rd_off + ramdisk_size > len(data):
        raise ValueError("vendor ramdisk beyond end of file")
    ramdisk = data[rd_off:rd_off + ramdisk_size]
    dtb_off = rd_off + align(ramdisk_size, ps)
    if dtb_off + img.dtb_size > len(data):
        raise ValueError("dtb beyond end of file")
    img.dtb = data[dtb_off:dtb_off + img.dtb_size]

    if img.version == 3:
        img.fragments = [{"type": 1, "name": "", "board_id": b"\x00" * BOARD_ID_SIZE,
                          "offset": 0, "data": ramdisk}]
        return img

    table_size, count, entry_size, bc_size = struct.unpack_from("<IIII", data, 2112)
    if entry_size < ENTRY_SIZE:
        raise ValueError(f"fragment entry size {entry_size} < {ENTRY_SIZE}")
    table_off = dtb_off + align(img.dtb_size, ps)
    if table_off + table_size > len(data):
        raise ValueError("fragment table beyond end of file")
    if count * entry_size > table_size:
        raise ValueError("fragment table smaller than entry_num * entry_size")

    for i in range(count):
        off = table_off + i * entry_size
        size, roff, ftype = struct.unpack_from("<III", data, off)
        name = data[off + 12:off + 12 + NAME_SIZE].split(b"\x00")[0].decode("ascii", "replace")
        board_id = data[off + 44:off + 44 + BOARD_ID_SIZE]
        if roff + size > len(ramdisk):
            raise ValueError(f"fragment {i} (type {ftype}) beyond vendor ramdisk")
        img.fragments.append({"type": ftype, "name": name, "board_id": board_id,
                              "offset": roff, "data": ramdisk[roff:roff + size]})

    if not any(f["data"] for f in img.fragments):
        # SPRD stock images keep the v4 header but leave the fragment table
        # empty: the whole vendor_ramdisk is the platform fragment.
        img.fragments = [{"type": 1, "name": "",
                          "board_id": b"\x00" * BOARD_ID_SIZE,
                          "offset": 0, "data": ramdisk}]

    bc_off = table_off + align(table_size, ps)
    if bc_off + bc_size > len(data):
        raise ValueError("bootconfig beyond end of file")
    img.bootconfig = data[bc_off:bc_off + bc_size]
    return img


def set_fragment(fragments, ftype, data, name=None):
    """Replace the first fragment of ftype (keeping its name/board_id), or append."""
    ftype = type_id(ftype)
    for frag in fragments:
        if frag["type"] == ftype:
            frag["data"] = data
            if name is not None:
                frag["name"] = name
            return frag
    frag = {"type": ftype, "name": name or "", "board_id": b"\x00" * BOARD_ID_SIZE,
            "data": data}
    fragments.append(frag)
    return frag


def drop_type(fragments, ftype):
    ftype = type_id(ftype)
    return [f for f in fragments if f["type"] != ftype]


def build(img, fragments, cmdline=None, pad_to=0, avb=None, partition_size=0):
    """Rebuild an image using img as header/dtb/bootconfig template.

    ``avb`` is an AvbTail (see load_avb_tail). When it is given the payload is
    followed by the embedded vbmeta, zero padding and the 64 byte AVB footer,
    and the result is exactly ``partition_size`` bytes long. Without ``avb``
    the historical behaviour (plain structural pack, optional zero padding) is
    kept unchanged.
    """
    ps = img.page_size
    cmd = img.cmdline if cmdline is None else cmdline
    if isinstance(cmd, str):
        cmd = cmd.encode()
    if len(cmd) >= 2048:
        raise ValueError("cmdline too long (>= 2048 bytes)")

    if not fragments:
        raise ValueError("no fragments to write")

    if img.version == 3:
        if len(fragments) != 1:
            raise ValueError("header v3 supports only one vendor ramdisk")
        ramdisk = fragments[0]["data"]
        total = len(ramdisk)
    else:
        total = sum(len(f["data"]) for f in fragments)

    # Copy the raw template header as the base so OEM fields (load addresses / name) are not zeroed
    raw = getattr(img, "raw_header", b"")
    if raw and len(raw) == img.header_size:
        hdr = bytearray(raw)
    else:
        hdr = bytearray(img.header_size)

    kernel_addr = getattr(img, "kernel_addr", 0) or DEFAULT_KERNEL_ADDR
    ramdisk_addr = getattr(img, "ramdisk_addr", 0) or DEFAULT_RAMDISK_ADDR
    tags_addr = getattr(img, "tags_addr", 0) or DEFAULT_TAGS_ADDR
    name = (getattr(img, "name", b"") or b"")[:NAME_LEN].ljust(NAME_LEN, b"\x00")

    hdr[:8] = MAGIC
    struct.pack_into("<II", hdr, 8, img.version, ps)
    struct.pack_into("<II", hdr, KERNEL_ADDR_OFF, kernel_addr, ramdisk_addr)
    struct.pack_into("<I", hdr, 24, total)
    hdr[28:2076] = cmd.ljust(2048, b"\x00")
    struct.pack_into("<I", hdr, TAGS_ADDR_OFF, tags_addr)
    hdr[NAME_OFF:NAME_OFF + NAME_LEN] = name
    struct.pack_into("<II", hdr, 2096, img.header_size, img.dtb_size)
    struct.pack_into("<Q", hdr, 2104, img.dtb_addr)

    table = b""
    if img.version == 4:
        off = 0
        chunks = []
        for f in fragments:
            chunks.append(struct.pack("<III", len(f["data"]), off, f["type"]))
            name = f.get("name", "").encode()[:NAME_SIZE].ljust(NAME_SIZE, b"\x00")
            board = (f.get("board_id") or b"")[:BOARD_ID_SIZE].ljust(BOARD_ID_SIZE, b"\x00")
            chunks.append(name + board)
            off += len(f["data"])
        table = b"".join(chunks)
        struct.pack_into("<IIII", hdr, 2112, len(table), len(fragments),
                         ENTRY_SIZE, len(img.bootconfig))

    out = bytearray(hdr)
    out += b"\x00" * (align(len(out), ps) - len(out))
    if img.version == 3:
        out += fragments[0]["data"]
    else:
        for f in fragments:
            out += f["data"]
    out += b"\x00" * (align(len(out), ps) - len(out))
    out += img.dtb
    out += b"\x00" * (align(len(out), ps) - len(out))
    if img.version == 4:
        out += table
        out += b"\x00" * (align(len(out), ps) - len(out))
        out += img.bootconfig
        out += b"\x00" * (align(len(out), ps) - len(out))

    content = len(out)
    if avb is not None:
        target = partition_size or pad_to
        if not target:
            raise ValueError("AVB tail needs partition_size (use --partition-size)")
        data, _vbmeta_offset = apply_avb_tail(bytes(out), avb, target, ps)
        return data, content
    if pad_to:
        if content > pad_to:
            raise ValueError(f"content {content}B exceeds pad target {pad_to}B")
        out += b"\x00" * (pad_to - content)
    return bytes(out), content


def platform_digest(data):
    """md5 of the platform fragment (v3: vendor ramdisk), None if absent."""
    import hashlib
    img = parse(data)
    for frag in img.fragments:
        if frag["type"] == 1:
            return hashlib.md5(frag["data"]).hexdigest()
    return None

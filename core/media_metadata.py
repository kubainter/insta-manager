"""
Lossless image metadata stripper — removes EXIF/GPS, XMP, IPTC and COM
metadata containers WITHOUT re-encoding a single pixel.

Uploaded operator photos land in assets/uploads under predictable URLs and
in backups, so GPS must never survive on disk (handoff: Studio EXIF/GPS).
Keeps:
- JPEG EXIF Orientation (tag 0x0112) re-emitted as a minimal one-tag EXIF
  block — pixels are not rotated, so portrait photos need the tag;
- ICC color profiles (APP2/iCCP/ICCP) — the pipeline converts to sRGB on
  read using them.

Supported: JPEG, PNG, WebP. Anything else returns False untouched.
"""
from __future__ import annotations

import struct
from pathlib import Path
from typing import Optional, Tuple

_JPEG_SOI = b"\xff\xd8"
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_ORIENTATION_TAG = 0x0112

# PNG chunks dropped entirely (metadata); everything else copied verbatim
# including CRC — IHDR/IDAT/IEND, PLTE, iCCP, sRGB, gAMA, cHRM, tRNS...
_PNG_DROP_CHUNKS = {b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"}

# WebP RIFF chunks dropped (metadata)
_WEBP_DROP_CHUNKS = {b"EXIF", b"XMP "}
# VP8X feature flags: bit layout in payload byte 0 (rsv-2 I A E X rsv-2);
# EXIF is 0x08, XMP is 0x04.
_VP8X_EXIF_BIT = 0x08
_VP8X_XMP_BIT = 0x04


# ---------------------------------------------------------------------------
# JPEG
# ---------------------------------------------------------------------------

def _minimal_orientation_exif(orientation: int) -> bytes:
    """APP1 payload: b"Exif\\0\\0" + little-endian TIFF with one IFD0 entry."""
    tiff = bytearray(b"II*\x00") + struct.pack("<I", 8)      # TIFF header, IFD @8
    tiff += struct.pack("<H", 1)                              # 1 entry
    tiff += struct.pack("<HHI", _ORIENTATION_TAG, 3, 1)       # tag, SHORT, count=1
    tiff += struct.pack("<HH", orientation, 0)                # value + pad
    tiff += struct.pack("<I", 0)                              # next IFD = none
    return b"Exif\x00\x00" + bytes(tiff)


def _extract_orientation(tiff: bytes) -> Optional[int]:
    """Parses a TIFF block (after the Exif\\0\\0 preamble) for tag 0x0112."""
    if len(tiff) < 8:
        return None
    endian = tiff[0:2]
    if endian == b"II":
        bo = "<"
    elif endian == b"MM":
        bo = ">"
    else:
        return None
    try:
        magic, ifd_off = struct.unpack_from(bo + "HI", tiff, 2)
    except struct.error:
        return None
    if magic != 42 or ifd_off + 2 > len(tiff):
        return None
    try:
        count = struct.unpack_from(bo + "H", tiff, ifd_off)[0]
    except struct.error:
        return None
    if count > 64:
        return None
    pos = ifd_off + 2
    for _ in range(count):
        if pos + 12 > len(tiff):
            break
        try:
            tag, typ, cnt = struct.unpack_from(bo + "HHI", tiff, pos)
        except struct.error:
            break
        if tag == _ORIENTATION_TAG and typ == 3 and cnt == 1:
            try:
                value = struct.unpack_from(bo + "H", tiff, pos + 8)[0]
            except struct.error:
                return None
            if 1 <= value <= 8:
                return value
            return None
        pos += 12
    return None


def _strip_jpeg(data: bytes) -> Optional[bytes]:
    """Returns stripped JPEG bytes, or None when malformed (leave untouched)."""
    if len(data) < 4 or not data.startswith(_JPEG_SOI):
        return None
    out = bytearray(data[:2])
    pos = 2
    changed = False
    size = len(data)
    while pos + 2 <= size:
        if data[pos] != 0xFF:
            # Trailing garbage — not a marker stream; bail out untouched.
            return None
        # Skip fill bytes 0xFF before the marker byte.
        mpos = pos + 1
        while mpos < size and data[mpos] == 0xFF:
            mpos += 1
        if mpos >= size:
            return None
        marker = data[mpos]
        seg_header_len = (mpos + 1) - pos  # number of 0xFF bytes + marker byte

        if marker == 0xDA:  # SOS — copy the rest verbatim, done.
            out += data[pos:]
            return bytes(out) if changed else bytes(data)
        if marker == 0xD9:  # EOI standalone
            out += data[pos:mpos + 1]
            pos = mpos + 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # standalone markers
            out += data[pos:mpos + 1]
            pos = mpos + 1
            continue

        # Segment with length (includes its own 2 bytes).
        seg_len_pos = mpos + 1
        if seg_len_pos + 2 > size:
            return None
        seg_len = struct.unpack_from(">H", data, seg_len_pos)[0]
        if seg_len < 2:
            return None
        seg_end = seg_len_pos + seg_len
        if seg_end > size:
            return None
        payload = data[seg_len_pos + 2:seg_end]

        if marker == 0xE1:  # APP1: Exif or XMP
            changed = True
            if payload.startswith(b"Exif\x00\x00"):
                orientation = _extract_orientation(payload[6:])
                if orientation is not None and orientation != 1:
                    new_payload = _minimal_orientation_exif(orientation)
                    out += bytes([0xFF, 0xE1]) + struct.pack(">H", len(new_payload) + 2) + new_payload
                # else: drop entirely
            # XMP / other APP1: drop entirely
        elif marker == 0xED or marker == 0xFE:  # APP13 IPTC, COM
            changed = True
        else:
            out += data[pos:seg_end]
        pos = seg_end

    # Reached EOF without SOS (truncated?) — treat as malformed, untouched.
    return None


# ---------------------------------------------------------------------------
# PNG
# ---------------------------------------------------------------------------

def _strip_png(data: bytes) -> Optional[bytes]:
    if len(data) < 8 or not data.startswith(_PNG_SIG):
        return None
    out = bytearray(data[:8])
    pos = 8
    size = len(data)
    changed = False
    while pos + 8 <= size:
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4:pos + 8]
        chunk_end = pos + 8 + length + 4  # data + CRC
        if chunk_end > size:
            return None
        if ctype in _PNG_DROP_CHUNKS:
            changed = True
        else:
            out += data[pos:chunk_end]
        pos = chunk_end
        if ctype == b"IEND":
            break
    return bytes(out) if changed else bytes(data)


# ---------------------------------------------------------------------------
# WebP (RIFF)
# ---------------------------------------------------------------------------

def _strip_webp(data: bytes) -> Optional[bytes]:
    if len(data) < 12 or data[0:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    out = bytearray(b"RIFF\x00\x00\x00\x00WEBP")
    pos = 12
    size = len(data)
    changed = False
    while pos + 8 <= size:
        fourcc = data[pos:pos + 4]
        clen = struct.unpack_from("<I", data, pos + 4)[0]
        payload_start = pos + 8
        payload_end = payload_start + clen
        if payload_end > size:
            return None
        padded = clen + (clen & 1)
        chunk_end = payload_start + padded
        if chunk_end > size:
            return None
        if fourcc in _WEBP_DROP_CHUNKS:
            changed = True
        else:
            payload = bytearray(data[payload_start:payload_end])
            if fourcc == b"VP8X" and len(payload) >= 4:
                payload[0] = payload[0] & ~(_VP8X_EXIF_BIT | _VP8X_XMP_BIT)
            out += fourcc
            out += struct.pack("<I", clen)
            out += bytes(payload)
            if clen & 1:
                out += b"\x00"
        pos = chunk_end
    if not changed or len(out) <= 12:
        return bytes(data)
    riff_size = len(out) - 8
    struct.pack_into("<I", out, 4, riff_size)
    return bytes(out)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def strip_image_metadata_bytes(data: bytes) -> Tuple[bytes, bool]:
    """Returns (possibly stripped bytes, changed?). Unsupported/malformed →
    the original bytes with changed=False."""
    if data.startswith(_JPEG_SOI):
        stripped = _strip_jpeg(data)
        if stripped is not None:
            return stripped, stripped != data
    elif data.startswith(_PNG_SIG):
        stripped = _strip_png(data)
        if stripped is not None:
            return stripped, stripped != data
    elif data[0:4] == b"RIFF" and len(data) >= 12 and data[8:12] == b"WEBP":
        stripped = _strip_webp(data)
        if stripped is not None:
            return stripped, stripped != data
    return data, False


def strip_image_metadata(path: Path) -> bool:
    """Removes EXIF/GPS/XMP/IPTC/COM metadata in place without re-encoding.

    Returns True when the file was rewritten, False when nothing was
    stripped or the format is unsupported/unparseable. Writes atomically via
    a sibling temp file; on failure the original is left untouched.
    """
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError:
        return False
    stripped, changed = strip_image_metadata_bytes(data)
    if not changed or stripped == data:
        return False
    tmp = path.parent / (path.name + ".tmpstrip")
    try:
        tmp.write_bytes(stripped)
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True

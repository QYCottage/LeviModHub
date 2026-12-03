"""Icon format, structural integrity, normalization and duplicate hashing."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - optional in stripped local envs
    Image = None
    ImageOps = None

try:  # JPEG XL is a Pillow plugin rather than a built-in decoder.
    import pillow_jxl  # noqa: F401
except ImportError:  # pragma: no cover - optional
    pillow_jxl = None


class IconOutputTooLarge(ValueError):
    """The normalized encoding exceeded the output cap; a lossy encode may fit."""


# What the catalog serves: formats the reference client decodes. Glide 5 on
# minSdk 28 hands bytes to BitmapFactory with no extra decoder registered, and
# BitmapFactory draws these three on every supported API level.
SUPPORTED_ICON_FORMATS = ("png", "webp", "jpeg")

# What we accept as input. Everything here is decoded and re-encoded, so a format
# the client cannot draw still works as a source. AVIF and JPEG XL are safe to
# accept precisely because they never reach a client unchanged.
ACCEPTED_INPUT_FORMATS = ("png", "webp", "jpeg", "avif", "jxl", "gif", "tiff", "bmp")

LOCAL_ICON_EXTENSIONS = (
    ".png", ".webp", ".jpg", ".jpeg", ".avif", ".jxl", ".gif", ".tif", ".tiff", ".bmp",
)
ICON_NORMALIZE_MODES = ("webp-lossless", "webp-lossy", "preserve")
DEFAULT_MAX_BYTES = 8 * 1024 * 1024  # 8 MiB input DoS guard
DEFAULT_FETCH_LIMIT = DEFAULT_MAX_BYTES
DEFAULT_OUTPUT_MAX_BYTES = 256 * 1024  # 256 KiB normalized output cap
DEFAULT_PRESERVE_MAX_BYTES = 1024 * 1024  # 1 MiB cap when preserve skips re-encode
DEFAULT_PRESERVE_MAX_DIM = 1024
DEFAULT_NORMALIZED_MAX_DIM = 512
DEFAULT_MIN_DIM = 32
DEFAULT_NOTE_DIM = 512
DECODE_MAX_PIXELS = 4096 * 4096
DEFAULT_MAX_METADATA_BYTES = 64 * 1024

_SCRIPT_MARKERS = (b"<svg", b"<script", b"<!doctype", b"<html", b"javascript:")
_EXEC_SIGNATURES = (b"\x7fELF", b"PK\x03\x04", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf")
_PIL_LOCK = threading.Lock()


@dataclass
class IconValidationResult:
    """Structured result for a single icon check."""

    source: str
    ok: bool = True
    detected_format: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    byte_size: int = 0
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    raw_bytes: Optional[bytes] = field(default=None, repr=False)
    # True when the check failed for a reason that may not repeat: a timeout, a
    # dropped connection, a 5xx. A caller can keep the previous icon instead of
    # dropping it over a blip.
    transient: bool = False

    def add_error(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)

    def add_warning(self, message: str) -> None:
        self.warnings.append(message)

    def add_note(self, message: str) -> None:
        self.notes.append(message)


@dataclass
class NormalizedIcon:
    """Canonical stripped and re-encoded (or preserved) icon ready for hub hosting."""

    data: bytes
    ext: str
    fmt: str
    width: int
    height: int
    sha256: str
    dhash: str
    note: str = ""


class _HttpsOnlyRedirectHandler(HTTPRedirectHandler):
    """Reject non-HTTPS redirect targets before following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError(f"Icon URL redirected to non-HTTPS destination: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTPS_OPENER = build_opener(_HttpsOnlyRedirectHandler)


def detect_image_format(data: bytes) -> Optional[str]:
    """Identify an accepted input format strictly from magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if data[:2] == b"BM":
        return "bmp"
    # ISO-BMFF: ....ftyp<brand>
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis", b"heic", b"heix"):
        return "avif" if data[8:12] in (b"avif", b"avis") else "heic"
    # JPEG XL: bare codestream, or the container's JXL signature box
    if data.startswith(b"\xff\x0a") or (len(data) >= 12 and data[4:12] == b"JXL \r\n\x87\n"):
        return "jxl"
    return None


def _contains_suspicious_payload(blob: bytes, check_leading_pe: bool = False) -> Optional[str]:
    lowered = blob.lower()
    for marker in _SCRIPT_MARKERS:
        if marker in lowered:
            return f"contains active/script marker {marker.decode('ascii', errors='replace')}"
    if check_leading_pe and (blob.startswith(b"MZ") or blob.startswith(b"#!")):
        return "starts with executable header"
    for sig in _EXEC_SIGNATURES:
        if sig in blob:
            return "contains embedded executable or archive signature"
    return None


def _validate_png_structure(data: bytes, result: IconValidationResult) -> None:
    if len(data) < 33:
        result.add_error("PNG file is truncated")
        return
    offset = 8
    seen_ihdr = False
    seen_iend = False
    metadata_bytes = 0

    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        ctype = data[offset + 4 : offset + 8]
        payload_start = offset + 8
        payload_end = payload_start + length
        if payload_end + 4 > len(data):
            result.add_error(f"PNG chunk {ctype!r} extends beyond EOF")
            return
        payload = data[payload_start:payload_end]
        expected_crc = struct.unpack(">I", data[payload_end : payload_end + 4])[0]
        if (zlib.crc32(ctype + payload) & 0xFFFFFFFF) != expected_crc:
            result.add_error(f"PNG chunk {ctype.decode('latin1', errors='replace')} failed CRC check")
            return

        if not seen_ihdr:
            if ctype != b"IHDR" or length != 13:
                result.add_error("PNG must start with a valid IHDR chunk")
                return
            seen_ihdr = True

        if ctype == b"acTL":
            result.add_error("Animated PNG (APNG) icons are not supported")
            return

        if ctype in (b"tEXt", b"zTXt", b"iTXt", b"eXIf"):
            metadata_bytes += length
            issue = _contains_suspicious_payload(payload)
            if issue:
                result.add_error(f"PNG metadata chunk {ctype.decode('ascii')} {issue}")
                return

        offset = payload_end + 4
        if ctype == b"IEND":
            if length != 0:
                result.add_error("PNG IEND chunk must be empty")
                return
            seen_iend = True
            break

    if not seen_iend:
        result.add_error("PNG is missing an IEND terminator chunk")
        return
    trailing = data[offset:]
    if trailing:
        if len(trailing) <= 16 and all(b in (0, 9, 10, 13, 32) for b in trailing):
            result.add_note(f"PNG has {len(trailing)} trailing padding byte(s) after IEND")
        else:
            result.add_error(f"PNG has {len(trailing)} trailing bytes after IEND (possible polyglot)")
            return
    if metadata_bytes > DEFAULT_MAX_METADATA_BYTES:
        result.add_note(f"PNG metadata chunks are large ({metadata_bytes} bytes)")


def _validate_jpeg_structure(data: bytes, result: IconValidationResult) -> None:
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        result.add_error("JPEG is missing SOI header")
        return

    pos = 2
    n = len(data)
    metadata_bytes = 0
    seen_eoi = False

    while pos < n:
        if data[pos] != 0xFF:
            result.add_error(f"Unexpected byte 0x{data[pos]:02x} outside JPEG marker")
            return
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1

        if marker == 0xD9:  # EOI
            seen_eoi = True
            break
        if marker in (0x00, 0x01) or (0xD0 <= marker <= 0xD8):
            continue
        if pos + 2 > n:
            result.add_error("JPEG marker segment is truncated")
            return
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            result.add_error(f"JPEG marker 0x{marker:02x} has invalid length {seg_len}")
            return

        payload = data[pos + 2 : pos + seg_len]
        if (0xE0 <= marker <= 0xEF) or marker == 0xFE:
            metadata_bytes += len(payload)
            issue = _contains_suspicious_payload(payload)
            if issue:
                result.add_error(f"JPEG segment 0x{marker:02x} {issue}")
                return

        pos += seg_len
        if marker == 0xDA:  # SOS
            while pos < n:
                if data[pos] != 0xFF:
                    pos += 1
                    continue
                if pos + 1 >= n:
                    result.add_error("JPEG entropy stream truncated")
                    return
                nxt = data[pos + 1]
                if nxt == 0x00 or (0xD0 <= nxt <= 0xD7) or nxt == 0xFF:
                    pos += 2 if nxt != 0xFF else 1
                    continue
                break

    if not seen_eoi:
        result.add_error("JPEG is missing an EOI terminator")
        return

    trailing = data[pos:]
    if len(trailing) > 16 or any(b not in (0, 9, 10, 13, 32) for b in trailing):
        result.add_error(f"JPEG has {len(trailing)} unexpected trailing bytes after EOI (possible polyglot)")
        return
    if metadata_bytes > DEFAULT_MAX_METADATA_BYTES:
        result.add_note(f"JPEG metadata segments are large ({metadata_bytes} bytes)")


def _validate_webp_structure(data: bytes, result: IconValidationResult) -> None:
    if len(data) < 20:
        result.add_error("WebP file is truncated")
        return
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size + 8 != len(data):
        result.add_error(
            f"WebP RIFF length mismatch (header declares {riff_size + 8} bytes, file has {len(data)})"
        )
        return

    offset = 12
    metadata_bytes = 0
    seen_image_chunk = False
    while offset + 8 <= len(data):
        fourcc = data[offset : offset + 4]
        chunk_size = struct.unpack("<I", data[offset + 4 : offset + 8])[0]
        padded = chunk_size + (chunk_size & 1)
        payload_start = offset + 8
        payload_end = payload_start + chunk_size
        if payload_start + padded > len(data):
            result.add_error(f"WebP chunk {fourcc!r} extends beyond RIFF bounds")
            return
        if fourcc in (b"ANIM", b"ANMF"):
            result.add_error("Animated WebP icons are not supported")
            return
        if fourcc in (b"VP8 ", b"VP8L", b"VP8X"):
            seen_image_chunk = True
        if fourcc in (b"EXIF", b"XMP "):
            metadata_bytes += chunk_size
            issue = _contains_suspicious_payload(data[payload_start:payload_end])
            if issue:
                result.add_error(f"WebP {fourcc.decode('ascii')} chunk {issue}")
                return
        offset = payload_start + padded

    if offset != len(data):
        result.add_error("WebP contains unaligned trailing bytes")
        return
    if not seen_image_chunk:
        result.add_error("WebP contains no VP8/VP8L/VP8X image chunk")
        return
    if metadata_bytes > DEFAULT_MAX_METADATA_BYTES:
        result.add_note(f"WebP metadata chunks are large ({metadata_bytes} bytes)")


def _validate_container_structure(data: bytes, fmt: str, result: IconValidationResult) -> None:
    """Deep chunk-level checks, where a parser exists.

    The other accepted inputs are decoded by Pillow and re-encoded to WebP, so a
    malformed container fails there; they get no chunk walker of their own.
    """
    if fmt == "png":
        _validate_png_structure(data, result)
    elif fmt == "jpeg":
        _validate_jpeg_structure(data, result)
    elif fmt == "webp":
        _validate_webp_structure(data, result)


def _decode_with_pillow(
    data: bytes,
    fmt: str,
    result: IconValidationResult,
    *,
    min_dim: int,
    note_dim: int,
    require_pillow: bool,
) -> None:
    if Image is None:
        if require_pillow:
            result.add_error("Pillow is required to decode and verify image pixels")
        else:
            result.add_note("Pillow is not installed locally; pixel decode check skipped")
        return

    with _PIL_LOCK:
        previous_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = DECODE_MAX_PIXELS
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.verify()
            with Image.open(io.BytesIO(data)) as img:
                # Checked before exif_transpose, which returns a fresh Image that
                # has lost n_frames -- an animated GIF would otherwise pass.
                if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
                    result.add_error("Animated icons are not supported")
                    return
                if ImageOps is not None:
                    img = ImageOps.exif_transpose(img)
                img.load()
                width, height = img.size
                pil_format = (img.format or "").lower()
        except Image.DecompressionBombError as error:
            result.add_error(f"Image exceeds safe decompression pixel limit: {error}")
            return
        except Exception as error:
            result.add_error(f"Image pixel decode failed ({fmt}): {error}")
            return
        finally:
            Image.MAX_IMAGE_PIXELS = previous_limit

    if pil_format and pil_format != fmt:
        result.add_error(f"Container format {fmt} does not match decoded format {pil_format}")
        return

    result.width = width
    result.height = height

    # Dimension checks are cosmetic at input time; normalization downscales oversized inputs.
    if width < min_dim or height < min_dim:
        result.add_note(f"Icon resolution {width}x{height} is below recommended {min_dim}x{min_dim}")
    elif width > note_dim or height > note_dim:
        result.add_note(f"Icon resolution {width}x{height} exceeds {note_dim}x{note_dim} (will be resized)")

    if fmt == "jpeg":
        result.add_note("JPEG icon has no alpha channel; PNG or WebP is recommended")

    if width > 0 and height > 0 and max(width, height) / min(width, height) > 1.5:
        result.add_note(f"Icon aspect ratio {width}x{height} is not near-square")


def compute_dhash(img: "Image.Image", hash_size: int = 8) -> str:
    """Compute a 64-bit difference hash (dHash) for near-duplicate icon detection."""
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = list(gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata())
    bits = 0
    for row in range(hash_size):
        offset = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return f"{bits:016x}"


def dhash_distance(hex_a: str, hex_b: str) -> int:
    """Hamming distance between two 64-bit hex dHashes."""
    return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()


def _has_visible_alpha(img: "Image.Image") -> bool:
    """True when any pixel is not fully opaque."""
    alpha = img.getchannel("A")
    return alpha.getextrema()[0] < 255


# Highest quality first: the first one that fits the cap is the one we keep.
_LOSSY_QUALITY_LADDER = (95, 92, 90, 88, 85, 82, 80, 77, 75, 72, 70, 65, 60, 55, 50)
_DOWNSCALE_FLOOR = 256


def _encode_webp_within_cap(
    img: "Image.Image",
    cap: int,
    *,
    allow_lossless: bool,
) -> tuple[bytes, str, int, int]:
    """Encode to WebP at the best quality that fits under ``cap`` bytes.

    Lossless is tried first when allowed. After that the encoder walks quality
    down from 95 and stops at the first size that fits, so the result is the
    highest quality the cap permits rather than a fixed guess. If even the lowest
    quality is too large, the image is scaled down and retried, which loses less
    than dropping the quality further.

    Returns (bytes, note, width, height).
    """
    if allow_lossless:
        out = io.BytesIO()
        img.save(out, format="WEBP", lossless=True, method=6)
        data = out.getvalue()
        if len(data) <= cap:
            return data, "", img.size[0], img.size[1]

    for quality in _LOSSY_QUALITY_LADDER:
        out = io.BytesIO()
        img.save(out, format="WEBP", quality=quality, method=6)
        data = out.getvalue()
        if len(data) <= cap:
            note = "" if allow_lossless else ""
            if allow_lossless:
                note = f"lossless exceeded the cap; saved lossy WebP at quality {quality}"
            return data, note, img.size[0], img.size[1]

    current = img
    while max(current.size) > _DOWNSCALE_FLOOR:
        current = current.resize(
            (max(1, int(current.size[0] * 0.85)), max(1, int(current.size[1] * 0.85))),
            Image.Resampling.LANCZOS,
        )
        for quality in (80, 70, 60, 50):
            out = io.BytesIO()
            current.save(out, format="WEBP", quality=quality, method=6)
            data = out.getvalue()
            if len(data) <= cap:
                return (
                    data,
                    f"scaled down to {current.size[0]}x{current.size[1]} and saved lossy WebP "
                    f"at quality {quality} to fit the cap",
                    current.size[0],
                    current.size[1],
                )

    raise IconOutputTooLarge(
        f"Normalized icon size exceeds the output cap of {cap} bytes even at the lowest quality"
    )


def normalize_icon_bytes(
    data: bytes,
    *,
    mode: str = "webp-lossless",
    max_dim: int = DEFAULT_NORMALIZED_MAX_DIM,
    output_max_bytes: int = DEFAULT_OUTPUT_MAX_BYTES,
) -> NormalizedIcon:
    """Validate/normalize icon bytes according to mode ('webp-lossless', 'webp-lossy', or 'preserve').

    Note: Pillow's WebP ``lossless=True`` ignores ``quality``, and Pillow does not expose
    WebP's true near-lossless mode (``near_lossless``).
    """
    if Image is None:
        raise RuntimeError("Pillow is required to normalize icons")
    if mode not in ICON_NORMALIZE_MODES:
        raise ValueError(f"icon_normalize must be one of {', '.join(ICON_NORMALIZE_MODES)}")

    fmt = detect_image_format(data)
    if fmt is None:
        raise ValueError("Unsupported icon format")

    note = ""
    if mode == "preserve" and fmt not in SUPPORTED_ICON_FORMATS:
        # Keeping the container would serve something the client cannot draw.
        mode = "webp-lossless"
        note = f"{fmt} input cannot be preserved; converted to WebP"

    with _PIL_LOCK:
        previous_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = DECODE_MAX_PIXELS
        try:
            with Image.open(io.BytesIO(data)) as img:
                if ImageOps is not None:
                    img = ImageOps.exif_transpose(img)
                img.load()
                orig_width, orig_height = img.size

                preserve = mode == "preserve"
                limit_dim = DEFAULT_PRESERVE_MAX_DIM if preserve else max_dim

                if img.mode not in ("RGB", "RGBA"):
                    has_alpha = "A" in img.getbands() or "transparency" in img.info
                    img = img.convert("RGBA" if has_alpha else "RGB")
                if img.mode == "RGBA" and not _has_visible_alpha(img):
                    # An opaque alpha channel costs bytes and buys nothing.
                    img = img.convert("RGB")
                if max(img.size) > limit_dim:
                    img.thumbnail((limit_dim, limit_dim), Image.Resampling.LANCZOS)
                width, height = img.size
                dhash = compute_dhash(img)

                # Rebuild from pixels so nothing carried in img.info survives: no
                # EXIF, no ICC profile, no PNG text chunks, no XMP.
                img = Image.frombytes(img.mode, img.size, img.tobytes())

                if preserve:
                    out = io.BytesIO()
                    save_format = {"jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}[fmt]
                    save_kwargs = {"optimize": True} if save_format in ("PNG", "JPEG") else {"method": 6}
                    img.save(out, format=save_format, **save_kwargs)
                    ext = "jpg" if fmt == "jpeg" else fmt
                else:
                    encoded, ladder_note, width, height = _encode_webp_within_cap(
                        img,
                        output_max_bytes,
                        allow_lossless=(mode == "webp-lossless"),
                    )
                    note = "; ".join(part for part in (note, ladder_note) if part)
                    ext, fmt = "webp", "webp"
        finally:
            Image.MAX_IMAGE_PIXELS = previous_limit

    if preserve:
        encoded = out.getvalue()
        cap = DEFAULT_PRESERVE_MAX_BYTES
        if len(encoded) > cap:
            raise IconOutputTooLarge(
                f"Normalized icon size {len(encoded)} bytes exceeds output cap of {cap} bytes"
            )
    return NormalizedIcon(
        data=encoded,
        ext=ext,
        fmt=fmt,
        width=width,
        height=height,
        sha256=hashlib.sha256(encoded).hexdigest(),
        dhash=dhash,
        note=note,
    )


def validate_icon_bytes(
    data: bytes,
    source: str,
    *,
    expected_ext: Optional[str] = None,
    file_path: Optional[Path] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    note_bytes: int = DEFAULT_OUTPUT_MAX_BYTES,
    min_dim: int = DEFAULT_MIN_DIM,
    note_dim: int = DEFAULT_NOTE_DIM,
    require_pillow: bool = False,
) -> IconValidationResult:
    """Validate icon bytes: structural checks reject; cosmetic checks record notes."""
    result = IconValidationResult(source=source, byte_size=len(data))

    if not data:
        result.add_error("Icon file is empty")
        return result
    if len(data) > max_bytes:
        result.add_error(f"Icon size {len(data)} bytes exceeds DoS limit of {max_bytes} bytes")
        return result
    if len(data) > note_bytes:
        result.add_note(f"Input icon size {len(data)} bytes exceeds {note_bytes} bytes (will be normalized)")

    lead_issue = _contains_suspicious_payload(data[:4096], check_leading_pe=True)
    if lead_issue:
        result.add_error(f"Icon rejected: {lead_issue}")
        return result

    fmt = detect_image_format(data)
    if fmt is None:
        result.add_error(
            "Unsupported or invalid image format; allowed formats are static PNG, WebP, and JPEG"
        )
        return result
    result.detected_format = fmt

    if expected_ext:
        ext_map = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}
        mapped = ext_map.get(expected_ext.lower())
        if mapped and mapped != fmt:
            result.add_note(f"File extension {expected_ext} does not match detected format {fmt}")

    _validate_container_structure(data, fmt, result)
    if not result.ok:
        return result

    _decode_with_pillow(
        data,
        fmt,
        result,
        min_dim=min_dim,
        note_dim=note_dim,
        require_pillow=require_pillow,
    )
    if not result.ok:
        return result


    if result.ok:
        result.raw_bytes = data
    return result


def validate_icon_file(path: Path, **kwargs) -> IconValidationResult:
    """Read and validate a local icon file."""
    try:
        data = path.read_bytes()
    except OSError as error:
        res = IconValidationResult(source=str(path))
        res.add_error(f"Could not read icon file: {error}")
        return res
    return validate_icon_bytes(
        data,
        str(path),
        expected_ext=path.suffix.lower(),
        file_path=path,
        **kwargs,
    )


def validate_icon_url(
    url: str,
    *,
    fetch_limit: int = DEFAULT_FETCH_LIMIT,
    timeout: int = 20,
    **kwargs,
) -> IconValidationResult:
    """Download and validate a remote HTTPS icon URL."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        res = IconValidationResult(source=url)
        res.add_error("Icon URL must use HTTPS")
        return res

    req = Request(
        url,
        headers={
            "Accept": "image/png,image/webp,image/jpeg,image/*;q=0.8",
            "User-Agent": "LeviModHub-icon-validator",
        },
    )
    try:
        with _HTTPS_OPENER.open(req, timeout=timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type == "image/svg+xml" or content_type.startswith("text/"):
                res = IconValidationResult(source=url)
                res.add_error(f"Disallowed Content-Type {content_type!r} for icon")
                return res
            data = response.read(fetch_limit + 1)
            if len(data) > fetch_limit:
                res = IconValidationResult(source=url, byte_size=len(data))
                res.add_error(f"Remote icon exceeds download limit of {fetch_limit} bytes")
                return res
    except HTTPError as error:
        res = IconValidationResult(source=url)
        res.add_error(f"HTTP {error.code} fetching icon")
        # 5xx and 429 are the server's problem, not the icon's; 404 and 403 mean
        # the file really is gone or blocked.
        res.transient = error.code >= 500 or error.code == 429
        return res
    except (URLError, TimeoutError, OSError) as error:
        res = IconValidationResult(source=url)
        reason = getattr(error, "reason", error)
        res.add_error(f"Network error fetching icon: {reason}")
        res.transient = True
        return res
    except ValueError as error:
        res = IconValidationResult(source=url)
        res.add_error(f"Network error fetching icon: {error}")
        return res

    ext = Path(parsed.path).suffix.lower()
    expected_ext = ext if ext in {".png", ".jpg", ".jpeg", ".webp"} else None
    return validate_icon_bytes(data, url, expected_ext=expected_ext, **kwargs)

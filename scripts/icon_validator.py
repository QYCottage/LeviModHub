"""Icon format, structural integrity, resolution, and ClamAV virus validation."""

from __future__ import annotations

import io
import os
import shutil
import struct
import subprocess
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - optional in stripped local envs
    Image = None
    ImageOps = None

try:  # Registers JXL codec with Pillow when pillow-jxl-plugin is installed.
    import pillow_jxl  # noqa: F401
    HAS_JXL_DECODER = True
except ImportError:
    HAS_JXL_DECODER = False


SUPPORTED_ICON_FORMATS = ("png", "jpeg", "jpegxl", "avif", "webp")
LOCAL_ICON_EXTENSIONS = (".png", ".webp", ".jpg", ".jpeg", ".avif", ".jxl")
DEFAULT_MAX_BYTES = 1024 * 1024  # 1 MiB hard cap
DEFAULT_WARN_BYTES = 256 * 1024  # 256 KiB soft warning
DEFAULT_MIN_DIM = 32
DEFAULT_MAX_DIM = 1024
DEFAULT_WARN_DIM = 512
DEFAULT_MAX_METADATA_BYTES = 64 * 1024
DEFAULT_FETCH_LIMIT = 2 * 1024 * 1024

_SCRIPT_MARKERS = (b"<svg", b"<script", b"<!doctype", b"<html", b"javascript:")
_EXEC_SIGNATURES = (b"\x7fELF", b"PK\x03\x04", b"\xca\xfe\xba\xbe", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf")
_ALLOWED_AVIF_BRANDS = {b"avif", b"avis"}


@dataclass
class IconValidationResult:
    """Structured result for a single icon check."""

    source: str
    ok: bool = True
    detected_format: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    byte_size: int = 0
    clamav_status: str = "not-run"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add_error(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)

    def add_warning(self, message: str) -> None:
        self.warnings.append(message)


def detect_image_format(data: bytes) -> Optional[str]:
    """Identify image format strictly from magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\x00\x00\x00\x0cJXL \r\n\x87\n") or data.startswith(b"\xff\x0a"):
        return "jpegxl"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        major = data[8:12]
        ftyp_size = struct.unpack(">I", data[:4])[0]
        ftyp_end = min(len(data), ftyp_size)
        brands = {major}
        for pos in range(16, ftyp_end - 3, 4):
            brands.add(data[pos : pos + 4])
        if brands & _ALLOWED_AVIF_BRANDS:
            return "avif"
        if b"jxl " in brands:
            return "jpegxl"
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
        actual_crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            result.add_error(f"PNG chunk {ctype.decode('latin1', errors='replace')} failed CRC check")
            return

        if not seen_ihdr:
            if ctype != b"IHDR" or length != 13:
                result.add_error("PNG must start with a valid IHDR chunk")
                return
            seen_ihdr = True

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
            result.add_warning(f"PNG has {len(trailing)} trailing padding byte(s) after IEND")
        else:
            result.add_error(f"PNG has {len(trailing)} trailing bytes after IEND (possible polyglot)")
            return
    if metadata_bytes > DEFAULT_MAX_METADATA_BYTES:
        result.add_warning(f"PNG metadata chunks are large ({metadata_bytes} bytes)")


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
        if marker == 0xDA:  # SOS: scan entropy stream to next real marker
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
        result.add_warning(f"JPEG metadata segments are large ({metadata_bytes} bytes)")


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
        result.add_warning(f"WebP metadata chunks are large ({metadata_bytes} bytes)")


def _validate_isobmff_structure(data: bytes, fmt: str, result: IconValidationResult) -> None:
    offset = 0
    n = len(data)
    boxes: list[bytes] = []
    metadata_bytes = 0

    while offset < n:
        if offset + 8 > n:
            result.add_error(f"{fmt.upper()} has truncated box header at offset {offset}")
            return
        size = struct.unpack(">I", data[offset : offset + 4])[0]
        btype = data[offset + 4 : offset + 8]
        header_len = 8
        if size == 1:
            if offset + 16 > n:
                result.add_error(f"{fmt.upper()} extended box {btype!r} truncated")
                return
            size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
            header_len = 16
        elif size == 0:
            result.add_error(f"{fmt.upper()} uses unbounded zero-length box {btype!r}")
            return

        if size < header_len or offset + size > n:
            result.add_error(f"{fmt.upper()} box {btype!r} has invalid size {size}")
            return

        payload = data[offset + header_len : offset + size]
        if btype in (b"meta", b"xml ", b"Exif", b"XMP ", b"mime"):
            metadata_bytes += len(payload)
            issue = _contains_suspicious_payload(payload)
            if issue:
                result.add_error(f"{fmt.upper()} metadata box {btype!r} {issue}")
                return

        boxes.append(btype)
        offset += size

    if offset != n:
        result.add_error(f"{fmt.upper()} has trailing bytes after ISOBMFF container")
        return

    if fmt == "avif":
        if not boxes or boxes[0] != b"ftyp" or b"meta" not in boxes:
            result.add_error("AVIF container is missing required ftyp/meta boxes")
            return
    elif fmt == "jpegxl":
        if len(boxes) < 2 or boxes[0] != b"JXL " or b"ftyp" not in boxes:
            result.add_error("JPEG XL container is missing required JXL/ftyp boxes")
            return
        if b"jxlc" not in boxes and b"jxlp" not in boxes:
            result.add_error("JPEG XL container has no jxlc/jxlp codestream box")
            return

    if metadata_bytes > DEFAULT_MAX_METADATA_BYTES * 4:
        result.add_warning(f"{fmt.upper()} metadata boxes are large ({metadata_bytes} bytes)")


def _validate_container_structure(data: bytes, fmt: str, result: IconValidationResult) -> None:
    if fmt == "png":
        _validate_png_structure(data, result)
    elif fmt == "jpeg":
        _validate_jpeg_structure(data, result)
    elif fmt == "webp":
        _validate_webp_structure(data, result)
    elif fmt == "avif":
        _validate_isobmff_structure(data, "avif", result)
    elif fmt == "jpegxl":
        if data.startswith(b"\x00\x00\x00\x0cJXL \r\n\x87\n"):
            _validate_isobmff_structure(data, "jpegxl", result)
        elif data.startswith(b"\xff\x0a"):
            if len(data) < 16:
                result.add_error("JPEG XL codestream is too small to be valid")
                return
            issue = _contains_suspicious_payload(data)
            if issue:
                result.add_error(f"JPEG XL codestream {issue}")
                return
        else:
            result.add_error("Unrecognized JPEG XL header")


def _decode_with_pillow(
    data: bytes,
    fmt: str,
    result: IconValidationResult,
    *,
    min_dim: int,
    max_dim: int,
    warn_dim: int,
    require_all_decoders: bool,
) -> None:
    if Image is None:
        if require_all_decoders:
            result.add_error("Pillow is required to decode and verify image pixels")
        else:
            result.add_warning("Pillow is not installed locally; pixel decode check skipped")
        return

    if fmt == "jpegxl" and not HAS_JXL_DECODER:
        if require_all_decoders:
            result.add_error("pillow-jxl-plugin is required to decode JPEG XL icons")
        else:
            result.add_warning("pillow-jxl-plugin is not installed locally; JPEG XL pixel decode skipped")
        return

    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = max_dim * max_dim * 4
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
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

    expected_pil = {"png": "png", "jpeg": "jpeg", "webp": "webp", "avif": "avif", "jpegxl": "jxl"}
    if pil_format and pil_format not in {expected_pil[fmt], fmt}:
        result.add_error(f"Container format {fmt} does not match decoded format {pil_format}")
        return

    result.width = width
    result.height = height

    if width < min_dim or height < min_dim:
        result.add_error(f"Icon resolution {width}x{height} is below minimum {min_dim}x{min_dim}")
    elif width > max_dim or height > max_dim:
        result.add_error(f"Icon resolution {width}x{height} exceeds maximum {max_dim}x{max_dim}")
    elif width > warn_dim or height > warn_dim:
        result.add_warning(f"Icon resolution {width}x{height} is larger than recommended {warn_dim}x{warn_dim}")

    if width > 0 and height > 0:
        ratio = max(width, height) / min(width, height)
        if ratio > 1.5:
            result.add_warning(f"Icon aspect ratio {width}x{height} is not near-square")


def _scan_with_clamav(
    data: Optional[bytes],
    file_path: Optional[Path],
    result: IconValidationResult,
    *,
    require_clamav: bool,
) -> None:
    clamscan = shutil.which("clamscan")
    if not clamscan:
        result.clamav_status = "unavailable"
        if require_clamav:
            result.add_error("ClamAV (clamscan) is required but not installed")
        return

    temp_path: Optional[Path] = None
    try:
        target = file_path
        if target is None:
            if data is None:
                return
            fd, raw_name = tempfile.mkstemp(prefix="levimod_icon_")
            temp_path = Path(raw_name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            target = temp_path

        proc = subprocess.run(
            [clamscan, "--no-summary", "--infected", str(target)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0:
            result.clamav_status = "clean"
        elif proc.returncode == 1:
            detail = (proc.stdout or proc.stderr).strip() or "malware signature matched"
            result.clamav_status = "infected"
            result.add_error(f"Virus scan failed: {detail}")
        else:
            detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
            result.clamav_status = "error"
            result.add_error(f"ClamAV scan error: {detail}")
    except subprocess.TimeoutExpired:
        result.clamav_status = "timeout"
        result.add_error("ClamAV scan timed out")
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)


def validate_icon_bytes(
    data: bytes,
    source: str,
    *,
    expected_ext: Optional[str] = None,
    file_path: Optional[Path] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    warn_bytes: int = DEFAULT_WARN_BYTES,
    min_dim: int = DEFAULT_MIN_DIM,
    max_dim: int = DEFAULT_MAX_DIM,
    warn_dim: int = DEFAULT_WARN_DIM,
    run_clamav: bool = True,
    require_clamav: bool = False,
    require_all_decoders: bool = False,
    is_local_repo_icon: bool = False,
) -> IconValidationResult:
    """Validate icon bytes for allowed formats, polyglots, resolution, and malware."""
    result = IconValidationResult(source=source, byte_size=len(data))

    if not data:
        result.add_error("Icon file is empty")
        return result
    if len(data) > max_bytes:
        result.add_error(f"Icon size {len(data)} bytes exceeds maximum {max_bytes} bytes")
        return result
    if len(data) > warn_bytes:
        result.add_warning(f"Icon size {len(data)} bytes exceeds recommended {warn_bytes} bytes")

    lead_issue = _contains_suspicious_payload(data[:4096], check_leading_pe=True)
    if lead_issue:
        result.add_error(f"Icon rejected: {lead_issue}")
        return result

    fmt = detect_image_format(data)
    if fmt is None:
        result.add_error(
            "Unsupported or invalid image format; allowed formats are PNG, JPEG, JPEG XL, AVIF, and WebP"
        )
        return result
    result.detected_format = fmt

    if expected_ext:
        ext_map = {
            ".png": "png",
            ".jpg": "jpeg",
            ".jpeg": "jpeg",
            ".jxl": "jpegxl",
            ".avif": "avif",
            ".webp": "webp",
        }
        mapped = ext_map.get(expected_ext.lower())
        if mapped and mapped != fmt:
            msg = f"File extension {expected_ext} does not match detected format {fmt}"
            if is_local_repo_icon:
                result.add_error(msg)
            else:
                result.add_warning(msg)

    if is_local_repo_icon and fmt in ("jpegxl", "avif"):
        result.add_warning(
            f"Local icon uses {fmt.upper()}; PNG or WebP is recommended for older Android/LeviLauncher compatibility"
        )

    _validate_container_structure(data, fmt, result)
    if not result.ok:
        return result

    _decode_with_pillow(
        data,
        fmt,
        result,
        min_dim=min_dim,
        max_dim=max_dim,
        warn_dim=warn_dim,
        require_all_decoders=require_all_decoders,
    )

    if run_clamav:
        _scan_with_clamav(data, file_path, result, require_clamav=require_clamav)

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
        is_local_repo_icon=True,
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
            "Accept": "image/png,image/jpeg,image/webp,image/avif,image/jxl,image/*;q=0.8",
            "User-Agent": "LeviModHub-icon-validator",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as response:
            if urlparse(response.geturl()).scheme != "https":
                res = IconValidationResult(source=url)
                res.add_error("Icon URL redirected to non-HTTPS destination")
                return res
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
        return res
    except URLError as error:
        res = IconValidationResult(source=url)
        res.add_error(f"Network error fetching icon: {error.reason}")
        return res

    ext = Path(parsed.path).suffix.lower()
    expected_ext = ext if ext in {".png", ".jpg", ".jpeg", ".jxl", ".avif", ".webp"} else None
    return validate_icon_bytes(data, url, expected_ext=expected_ext, **kwargs)

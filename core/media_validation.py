"""Upload content verification: file signatures, extension/MIME consistency,
image dimensions, and (when ffprobe is available) video metadata.

Never trust the client-supplied extension or Content-Type alone: a renamed
executable/script must be rejected, and malformed media must fail cleanly
instead of reaching a platform adapter.
"""
import json, os, struct, subprocess, shutil

VIDEO_EXT = {".mp4": "video/mp4", ".mov": "video/quicktime",
             ".webm": "video/webm", ".m4v": "video/x-m4v"}
IMAGE_EXT = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
             ".webp": "image/webp", ".gif": "image/gif"}


class MediaValidationError(ValueError):
    pass


def _read_head(fileobj, count=64):
    try:
        pos = fileobj.tell()
    except Exception:
        pos = None
    try:
        fileobj.seek(0)
        head = fileobj.read(count)
    finally:
        try:
            fileobj.seek(pos or 0)
        except Exception:
            pass
    return head or b""


def sniff_format(head):
    """Return canonical format name from magic bytes, or '' if unknown."""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].decode("latin1", "ignore")
        if brand.startswith("qt"):
            return "mov"
        return "mp4"  # mp4/m4v/isom/avc1 brands all use the MP4 container
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return ""


_EXT_FORMAT = {".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".webm": "webm",
               ".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png",
               ".webp": "webp", ".gif": "gif"}


def image_dimensions(fileobj, fmt):
    """(width, height) from image headers, or (None, None)."""
    head = _read_head(fileobj, 65536)
    try:
        if fmt == "png" and len(head) >= 24:
            return struct.unpack(">II", head[16:24])
        if fmt == "gif" and len(head) >= 10:
            return struct.unpack("<HH", head[6:10])
        if fmt == "webp" and len(head) >= 30:
            if head[12:16] == b"VP8X":
                w = int.from_bytes(head[24:27], "little") + 1
                h = int.from_bytes(head[27:30], "little") + 1
                return w, h
            if head[12:15] == b"VP8":
                w = struct.unpack("<H", head[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", head[28:30])[0] & 0x3FFF
                return w, h
        if fmt == "jpeg":
            i = 2
            while i + 9 < len(head):
                if head[i] != 0xFF:
                    i += 1
                    continue
                marker = head[i + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    h, w = struct.unpack(">HH", head[i + 5:i + 9])
                    return w, h
                length = struct.unpack(">H", head[i + 2:i + 4])[0]
                i += 2 + length
    except Exception:
        return None, None
    return None, None


def probe_video(path):
    """Duration/dimensions via ffprobe when available; {} otherwise.
    Bounded time; malformed files return {} rather than raising."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not path or not os.path.exists(path):
        return {}
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,duration",
             "-show_entries", "format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=20)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return {}
    stream = (data.get("streams") or [{}])[0]
    duration = stream.get("duration") or (data.get("format") or {}).get("duration")
    result = {}
    if stream.get("width"):
        result["width"] = int(stream["width"])
    if stream.get("height"):
        result["height"] = int(stream["height"])
    if duration:
        try:
            result["duration_seconds"] = int(float(duration))
        except (TypeError, ValueError):
            pass
    return result


def validate_upload(uploaded, kind):
    """Verify signature + extension + declared MIME agree with `kind`.
    Returns dict(format, mime_type, width, height). Raises
    MediaValidationError with a user-presentable message."""
    ext = os.path.splitext(uploaded.name or "")[1].lower()
    allowed = VIDEO_EXT if kind == "video" else IMAGE_EXT
    if ext not in allowed:
        raise MediaValidationError(
            f"Unsupported {kind} format '{ext}'. Allowed: {', '.join(sorted(allowed))}.")
    head = _read_head(uploaded)
    if len(head) < 12:
        raise MediaValidationError("That file is too small or truncated to be valid media.")
    fmt = sniff_format(head)
    if not fmt:
        raise MediaValidationError(
            "That file's contents do not match a supported "
            f"{kind} format (signature check failed).")
    if fmt != _EXT_FORMAT[ext]:
        raise MediaValidationError(
            f"File extension {ext} does not match its actual contents ({fmt}). "
            "Rename/re-export the file correctly and try again.")
    declared = (getattr(uploaded, "content_type", "") or "").lower()
    if declared and declared not in allowed.values() and declared != "application/octet-stream":
        raise MediaValidationError(
            f"Declared content type {declared} does not match a {kind} upload.")
    width = height = None
    if kind == "image":
        width, height = image_dimensions(uploaded, fmt)
        if not width or not height:
            raise MediaValidationError("That image appears malformed (no readable dimensions).")
    return {"format": fmt, "mime_type": allowed[ext],
            "width": width, "height": height}

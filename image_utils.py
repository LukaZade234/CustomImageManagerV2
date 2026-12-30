import hashlib
import io
import os

from PIL import Image, ImageOps

import logs

# Pillow 9.1+ exposes LANCZOS on Image.Resampling (preferred for type checkers).
# Older Pillow used Image.LANCZOS.
try:
    _RESAMPLE = Image.Resampling.LANCZOS
except AttributeError:
    _RESAMPLE = Image.LANCZOS  # type: ignore[attr-defined]

# Max dimension (width or height) to reduce memory usage on small instances.
# Large images (e.g. 4000x4000) can use 64MB+ in RGBA; 2048 keeps it ~16MB.
MAX_DIMENSION = 2048
# Reject images larger than this (avoids loading huge images into memory at all).
# 4096x4096 RGBA ≈ 64MB; 7500x7500 ≈ 225MB causes OOM on 1GB instances.
MAX_DIMENSION_REJECT = 4096
# If file is under this size, skip the hard reject for dimensions above MAX_DIMENSION_REJECT.
# JPEGs under this size can still decode to huge PNGs — we always resize by MAX_DIMENSION below.
# Should match MAX_FILE_SIZE in upload_imgchest.py.
MAX_FILE_SIZE_SKIP_DIM_CHECK = 30 * 1024 * 1024  # 30MB

# Uploads are stored as real PNGs, because the link has to end in .png.
#
# Mudae's $ai command will not accept a still whose URL does not end in .png.
# Uploads used to be WebP bytes under a .png name, which was far smaller, and
# worked while ImgChest took a link's extension from the filename. Between
# 2026-12-29 and 2026-12-30 it began taking it from the bytes: WebP comes back
# as a .webp link whatever the file is called, and the same file is a 404 under
# .png. So the bytes now have to match the name. The gallery is unaffected by
# the larger files; it renders our own thumbnails.
#
# The exception is an animated GIF, which is uploaded untouched and must keep a
# `.gif` name: `imgchest_utils.upload_to_imgchest` swaps the suffix for it.
UPLOAD_SUFFIX = ".png"
# What uploads were encoded at before that. Only `legacy_content_hash` uses it,
# and changing it would stop older images being recognised as duplicates.
_LEGACY_WEBP_QUALITY = 90

# Read from the file's own bytes rather than its name. Deciding by extension is
# how WebP files came to be stored under .png names without anyone noticing, and
# how an uploaded file could skip the checks below entirely.
_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "PNG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"\xff\xd8\xff", "JPEG"),
)


def detect_format(file_path):
    """The real format of a file, from its magic bytes. None if unrecognised."""
    try:
        with open(file_path, "rb") as handle:
            head = handle.read(16)
    except OSError:
        return None
    for magic, name in _MAGIC:
        if head.startswith(magic):
            return name
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    return None


def is_animated(file_path):
    """True for a GIF or WebP carrying more than one frame."""
    try:
        with Image.open(file_path) as img:
            return getattr(img, "n_frames", 1) > 1
    except Exception:
        return False


_logger = logs.get(__name__)


def _log(msg):
    """Prose, deliberately.

    These messages describe one step of a retry loop or a conversion, where the
    useful thing is the running commentary rather than a queryable event. They
    go through the logger so they carry a level and a timestamp and land in the
    same stream as everything else.
    """
    _logger.info(msg)


def validate_image_file(file_path):
    """Returns (True, None) if valid image, else (False, error_message)."""
    try:
        with Image.open(file_path) as img:
            img.verify()
        return True, None
    except Exception as e:
        return False, f"Invalid image file: {str(e)}"


def _output_path_for(input_path):
    """A path distinct from the input.

    Writing the encoded image over the file Pillow is reading works only as long
    as every branch happens to have forced the pixels into memory first. That is
    an easy thing to break and a hard thing to notice, so the output always gets
    its own name and the caller cleans both up.
    """
    base, _ = os.path.splitext(input_path)
    return f"{base}.prepared{UPLOAD_SUFFIX}"


def prepare_for_upload(input_path):
    """Normalise an image for ImgChest. Returns (path, None) or (None, error).

    Output is always a real PNG; see UPLOAD_SUFFIX above for why.

    Re-encoding is not only about size. It is also what caps the dimensions,
    applies EXIF rotation and, by rewriting the pixels, strips metadata: a photo
    straight off a phone carries GPS coordinates, and this library is public.
    Passing a file through untouched skips all of that, which is what the old
    `.png` fast path did — and why there are images in the library 11,036px
    across.
    """
    file_size = os.path.getsize(input_path)
    file_size_mb = file_size / (1024 * 1024)
    source_format = detect_format(input_path)
    _log(f"prepare start: {input_path} ({file_size_mb:.2f} MB, detected {source_format})")
    skip_dim_check = file_size <= MAX_FILE_SIZE_SKIP_DIM_CHECK

    try:
        with Image.open(input_path) as img:
            w, h = img.size
            _log(f"opened image: {w}x{h} px, format={img.format}")

            if not skip_dim_check and (w > MAX_DIMENSION_REJECT or h > MAX_DIMENSION_REJECT):
                _log(f"REJECT: dimensions {w}x{h} exceed max {MAX_DIMENSION_REJECT}px")
                return None, f"Image too large ({w}×{h}px, max {MAX_DIMENSION_REJECT}px)"

            img = ImageOps.exif_transpose(img)
            w, h = img.size

            if w > MAX_DIMENSION or h > MAX_DIMENSION:
                ratio = min(MAX_DIMENSION / w, MAX_DIMENSION / h)
                new_size = (int(w * ratio), int(h * ratio))
                _log(f"resizing {w}x{h} -> {new_size[0]}x{new_size[1]} (ratio={ratio:.3f})")
                img = img.resize(new_size, _RESAMPLE)

            # Alpha costs bytes for images that do not use it.
            img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "PA") else "RGB")

            # No size loop: at MAX_DIMENSION square even incompressible RGBA is
            # about 16 MB, well inside ImgChest's 30 MB limit.
            output_path = _output_path_for(input_path)
            _log(f"encoding PNG to {output_path}")
            # Pillow would otherwise copy the source's colour profile across,
            # which is wrong after a conversion from, say, CMYK.
            img.save(output_path, "PNG", icc_profile=None)

            _log(f"prepare done: {output_path} ({os.path.getsize(output_path) / 1024:.0f} KB)")
            return output_path, None

    except Exception as e:
        _log(f"prepare FAILED: {input_path}: {type(e).__name__}: {e}")
        return None, f"Could not process image: {e}"


def read_image_dimensions(path):
    """(width, height) for an image on disk, or None if it cannot be read.

    Opening with Pillow only parses the header, so this costs a few hundred
    bytes of I/O rather than decoding the whole image. Never raises: a missing
    size is a degraded gallery, not a failed upload.
    """
    try:
        with Image.open(path) as img:
            width, height = img.size
        if width > 0 and height > 0:
            return width, height
    except Exception as e:
        _log(f"read_image_dimensions failed for {path}: {type(e).__name__}: {e}")
    return None


def content_hash(path):
    """sha256 of a file's bytes as hex, or None if it cannot be read.

    This is the duplicate fingerprint, and it is deliberately the *raw* bytes
    rather than the normalised output: the same file must hash the same on any
    machine and any Pillow version, and an encoder change must never make an
    existing row unrecognisable. The cost is that a re-encoded or resized copy
    of the same picture hashes differently; catching those is a separate,
    perceptual problem (see the duplicate-detection work), not this one.

    Streamed, so a 30 MB file costs a 1 MB buffer rather than 30.
    """
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as e:
        _log(f"content_hash failed for {path}: {type(e).__name__}: {e}")
        return None
    return digest.hexdigest()


def legacy_content_hash(prepared_path):
    """The `content_hash` this image would have had when uploads were WebP.

    Rows added before 2026-12-30 carry the hash of a WebP encoding, so a PNG's
    own hash can never match them. Re-encoding the prepared pixels the old way
    reproduces it. None if the file cannot be read.
    """
    buffer = io.BytesIO()
    try:
        with Image.open(prepared_path) as img:
            img.save(buffer, "WEBP", quality=_LEGACY_WEBP_QUALITY, method=4)
    except Exception as e:
        _log(f"legacy_content_hash failed for {prepared_path}: {type(e).__name__}: {e}")
        return None
    return hashlib.sha256(buffer.getvalue()).hexdigest()

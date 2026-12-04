import re
from io import BytesIO
from os import SEEK_END

from PIL import Image, ImageOps, UnidentifiedImageError


DEFAULT_BACKGROUND = "#191919"
DEFAULT_STAMP_COLOR = "#191919"
IMAGE_LIMIT_MB = 10
IMAGE_LIMIT = IMAGE_LIMIT_MB * 1024 * 1024
SAVED_IMAGE_LIMIT = 250 * 1024
ARTWORK_SIZES = {"logo": (480, 150), "banner": (1125, 432)}


def color(value):
    if not re.fullmatch(r"#[\da-fA-F]{6}", value, re.ASCII):
        raise ValueError("Choose a valid card color.")
    return value.lower()


def foreground(background):
    channels = [int(background[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
              for value in channels]
    luminance = sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))
    return "#ffffff" if luminance < 0.179 else "#000000"


def artwork(upload, kind):
    source = upload.stream
    size = source.seek(0, SEEK_END)
    if size > IMAGE_LIMIT:
        raise ValueError(f"Each image must be {IMAGE_LIMIT_MB} MB or smaller.")
    source.seek(0)
    bounds = ARTWORK_SIZES[kind]
    try:
        with Image.open(source, formats=("PNG", "JPEG")) as original:
            max_pixels = 50_000_000 if original.format == "JPEG" else 24_000_000
            if original.width * original.height > max_pixels or getattr(original, "is_animated", False):
                raise ValueError("Choose a still image with fewer pixels.")
            if original.format == "JPEG":
                scale = min(1, max(bounds) / max(original.size))
                original.draft("RGB", tuple(max(1, round(side * scale)) for side in original.size))
            image = ImageOps.exif_transpose(original).convert("RGBA")
            image.thumbnail(bounds, Image.Resampling.LANCZOS)
            image.info.clear()
            output = BytesIO()
            image.save(output, "PNG", optimize=True)
            if output.tell() <= SAVED_IMAGE_LIMIT:
                return output.getvalue()
            while True:
                output = BytesIO()
                image.quantize(method=Image.Quantize.FASTOCTREE).save(output, "PNG", optimize=True)
                if output.tell() <= SAVED_IMAGE_LIMIT:
                    return output.getvalue()
                image.thumbnail(tuple(max(1, side * 3 // 4) for side in image.size), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("Choose a readable PNG or JPEG image.") from None

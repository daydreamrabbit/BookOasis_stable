"""Render one bounded JPEG for OPDS after the caller has authorized its source."""
from io import BytesIO

from PIL import Image, ImageOps


MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 12_000_000


def _webp_fits(header):
    # Pillow opens a WebP animation decoder before exposing Image.size. Read the
    # canvas from the RIFF header before that decoder can allocate frame buffers.
    if header[:4] != b'RIFF' or header[8:12] != b'WEBP':
        return True
    if len(header) < 30:
        return False
    chunk = header[12:16]
    if chunk == b'VP8X':
        width = 1 + int.from_bytes(header[24:27], 'little')
        height = 1 + int.from_bytes(header[27:30], 'little')
    elif chunk == b'VP8L' and header[20] == 0x2f:
        dimensions = int.from_bytes(header[21:25], 'little')
        width = 1 + (dimensions & 0x3fff)
        height = 1 + ((dimensions >> 14) & 0x3fff)
    elif chunk == b'VP8 ' and header[23:26] == b'\x9d\x01\x2a':
        width = int.from_bytes(header[26:28], 'little') & 0x3fff
        height = int.from_bytes(header[28:30], 'little') & 0x3fff
    else:
        return False
    return 0 < width * height <= MAX_PIXELS


def jpeg_thumbnail(source, size):
    if size > MAX_BYTES or not _webp_fits(source.read(30)):
        return None
    source.seek(0)
    try:
        with Image.open(source, formats=('JPEG', 'PNG', 'WEBP', 'GIF')) as image:
            if image.width * image.height > MAX_PIXELS:
                return None
            image.thumbnail((384, 384), Image.Resampling.LANCZOS)
            rgba = ImageOps.exif_transpose(image).convert('RGBA')
            flat = Image.new('RGB', rgba.size, 'white')
            flat.paste(rgba, mask=rgba.getchannel('A'))
            encoded = BytesIO()
            flat.save(encoded, format='JPEG', quality=82)
            return encoded.getvalue()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        return None


def jpeg_page(content):
    """Return a full-size PSE page, or None if it cannot be rendered within budget."""
    from utils.safe_image import open_image

    # Ordinary JPEGs keep their compressed bytes and EXIF. Opening a JPEG header
    # identifies the format without allocating its pixel buffer.
    is_jpeg = content.startswith(b'\xff\xd8\xff')
    if not is_jpeg and (len(content) > MAX_BYTES or not _webp_fits(content[:30])):
        return None
    try:
        with open_image(BytesIO(content)) as image:
            if image.format in ('JPEG', 'MPO'):
                return content
            if image.width * image.height > MAX_PIXELS:
                return None
            ImageOps.exif_transpose(image, in_place=True)
            if image.has_transparency_data:
                layer = image if image.mode == 'RGBA' else image.convert('RGBA')
                page = Image.new('RGB', layer.size, 'white')
                page.paste(layer, mask=layer.getchannel('A'))
            else:
                page = image if image.mode in ('RGB', 'L') else image.convert('RGB')
            encoded = BytesIO()
            page.save(encoded, format='JPEG', quality=90)
            return encoded.getvalue()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        return None

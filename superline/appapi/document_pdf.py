"""Wrap JPEG and non-interlaced PNG samples in a single-page PDF."""
import struct
import zlib
from dataclasses import dataclass, field
from threading import BoundedSemaphore

PNG = b"\x89PNG\r\n\x1a\n"
MAX_PIXELS = 32_000_000
MAX_SAMPLE_BYTES = 64 * 1024 * 1024
_CONVERSIONS = BoundedSemaphore(2)


class ConversionBusy(Exception):
    pass


@dataclass
class Image:
    width: int
    height: int
    image_data: bytes
    color: bytes
    decode: bytes
    bits: int = 8
    mask: bytes = b""
    alpha: bytes | None = field(default=None, repr=False)
    orientation: int = 1

    def stream(self):
        head = (f"/Type /XObject /Subtype /Image /Width {self.width} /Height {self.height} "
                f"/BitsPerComponent {self.bits} /ColorSpace ").encode()
        return _stream(head + self.color + b" " + self.decode + self.mask, self.image_data)


def _size(width, height):
    if not 0 < width <= 16000 or not 0 < height <= 16000 or width * height > MAX_PIXELS:
        raise ValueError("invalid image size")


def _exif_orientation(segment):
    if not segment.startswith(b"Exif\0\0"):
        return 1
    tiff = segment[6:]
    endian = {b"II": "<", b"MM": ">"}.get(tiff[:2])
    if not endian or len(tiff) < 8:
        return 1
    magic, offset = struct.unpack_from(endian + "HI", tiff, 2)
    if magic != 42 or not 8 <= offset <= len(tiff) - 2:
        return 1
    count = struct.unpack_from(endian + "H", tiff, offset)[0]
    for pos in range(offset + 2, min(offset + 2 + 12 * count, len(tiff) - 11), 12):
        tag, kind, size, value = struct.unpack_from(endian + "HHIH", tiff, pos)
        if tag == 0x112 and kind == 3 and size == 1 and 1 <= value <= 8:
            return value
    return 1


def _jpeg(data):
    pos, orientation = 2, 1
    while pos + 4 < len(data) and data[pos] == 255:
        marker = data[pos + 1]
        if marker == 255:
            pos += 1
            continue
        length = int.from_bytes(data[pos + 2:pos + 4])
        if length < 2 or pos + 2 + length > len(data) or marker in (0xDA, 0xD9):
            break
        if marker == 0xE1 and orientation == 1:
            orientation = _exif_orientation(data[pos + 4:pos + 2 + length])
        if marker in (0xC0, 0xC1, 0xC2) and length >= 8:
            bits, height, width, components = struct.unpack_from(">BHHB", data, pos + 4)
            _size(width, height)
            colors = {1: b"/DeviceGray", 3: b"/DeviceRGB", 4: b"/DeviceCMYK"}
            if bits == 8 and components in colors and data.endswith(b"\xff\xd9"):
                decode = b"/Filter /DCTDecode"
                if components == 4 and b"Adobe" in data[:pos]:
                    decode += b" /Decode [1 0 1 0 1 0 1 0]"
                return Image(width, height, data, colors[components], decode, orientation=orientation)
            break
        pos += length + 2
    raise ValueError("unsupported JPEG")


def _predictor(width, channels, bits):
    return (f"/Filter /FlateDecode /DecodeParms << /Predictor 15 /Colors {channels} "
            f"/BitsPerComponent {bits} /Columns {width} >>").encode()


def _png_chunks(data, *, verify_checksum=True):
    data = memoryview(data)
    pos = len(PNG)
    while pos + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 8 + size
        if end + 4 > len(data):
            break
        content = data[pos + 8:end]
        checksum = struct.unpack_from(">I", data, end)[0]
        if verify_checksum and zlib.crc32(content, zlib.crc32(kind)) != checksum:
            raise ValueError("invalid PNG checksum")
        yield kind, content
        if kind == b"IEND":
            return
        pos = end + 4
    raise ValueError("incomplete PNG")


def _palette_mask(transparent):
    first = last = None
    for index, opacity in enumerate(transparent):
        if opacity == 0:
            if last is not None and index != last + 1:
                raise ValueError("unsupported PNG palette transparency")
            if first is None:
                first = index
            last = index
        elif opacity != 255:
            raise ValueError("unsupported PNG palette transparency")
    return b" /Mask [%d %d]" % (first, last) if first is not None else b""


def _png(data):
    chunks = _png_chunks(data)
    kind, header = next(chunks)
    if kind != b"IHDR" or len(header) != 13:
        raise ValueError("invalid PNG header")
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", header)
    _size(width, height)
    mode = {0: (1, b"/DeviceGray"), 2: (3, b"/DeviceRGB"), 3: (1, b""),
            4: (2, b"/DeviceGray"), 6: (4, b"/DeviceRGB")}
    valid_bits = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    if compression or filtering or interlace or depth not in valid_bits.get(color, ()):
        raise ValueError("unsupported PNG encoding")
    channels, space = mode[color]
    seen_data, palette, mask = False, None, None
    for kind, content in chunks:
        if kind == b"IDAT":
            if color == 3 and palette is None:
                raise ValueError("missing PNG palette")
            seen_data = True
        elif kind == b"PLTE":
            maximum = (1 << depth) if color == 3 else 256
            if mask is not None or seen_data or palette is not None or color in (0, 4) or not (
                    3 <= len(content) <= 3 * maximum and len(content) % 3 == 0):
                raise ValueError("invalid PNG palette")
            palette = content
        elif kind == b"tRNS":
            if seen_data or mask is not None:
                raise ValueError("invalid PNG transparency order")
            if color == 3 and palette is not None and 1 <= len(content) <= len(palette) // 3:
                mask = _palette_mask(content)
            elif color in (0, 2) and len(content) == 2 * channels:
                values = struct.unpack(">" + "H" * channels, content)
                if any(value >= 1 << depth for value in values):
                    raise ValueError("invalid PNG transparency sample")
                mask = b" /Mask [" + b" ".join(f"{value} {value}".encode() for value in values) + b"]"
            else:
                raise ValueError("invalid PNG transparency length or color type")
    if not seen_data:
        raise ValueError("missing PNG samples")
    stride = 1 + (width * channels * depth + 7) // 8
    if stride * height > MAX_SAMPLE_BYTES:
        raise ValueError("too many PNG samples")
    # Collect compressed samples only after every chunk's metadata has been checked.
    idat = bytearray()
    for kind, content in _png_chunks(data, verify_checksum=False):
        if kind == b"IDAT":
            idat.extend(content)
    inflated = zlib.decompressobj()
    filtered = inflated.decompress(idat, stride * height + 1)
    if len(filtered) != stride * height or not inflated.eof or inflated.unused_data:
        raise ValueError("invalid PNG samples")
    if any(filtered[offset] > 4 for offset in range(0, len(filtered), stride)):
        raise ValueError("invalid PNG predictor")
    compressed, mask, alpha = idat, mask or b"", None
    if color == 3:
        space = b"[/Indexed /DeviceRGB %d <%s>]" % (len(palette) // 3 - 1, palette.hex().encode())
    elif color in (4, 6):
        channels -= 1
        compressed, alpha = _separate_alpha(filtered, width, stride, channels, depth)
        mask = b" /SMask 6 0 R"
    return Image(width, height, compressed, space, _predictor(width, channels, depth),
                 bits=depth, mask=mask, alpha=alpha)


def _separate_alpha(filtered, width, stride, channels, depth):
    """PNG predictors operate independently on each channel's bytes."""
    sample_size = depth // 8
    step = (channels + 1) * sample_size
    rgb, alpha = zlib.compressobj(1), zlib.compressobj(1)
    data, mask = [], []
    for offset in range(0, len(filtered), stride):
        row = filtered[offset:offset + stride]
        values = bytearray(1 + width * channels * sample_size)
        opacity = bytearray(1 + width * sample_size)
        values[0] = opacity[0] = row[0]
        for i in range(channels * sample_size):
            values[1 + i::channels * sample_size] = row[1 + i::step]
        for i in range(sample_size):
            opacity[1 + i::sample_size] = row[1 + channels * sample_size + i::step]
        data.append(rgb.compress(values))
        mask.append(alpha.compress(opacity))
    data.append(rgb.flush())
    mask.append(alpha.flush())
    return b"".join(data), b"".join(mask)


def _stream(options, data):
    return b"<< " + options + b" /Length %d >>\nstream\n" % len(data) + data + b"\nendstream"


def single_page(content, mime):
    if not _CONVERSIONS.acquire(blocking=False):
        raise ConversionBusy
    try:
        return _single_page(content, mime)
    finally:
        _CONVERSIONS.release()


def _single_page(content, mime):
    image = _jpeg(content) if mime == "image/jpeg" else _png(content)
    w, h = (image.height, image.width) if image.orientation >= 5 else (image.width, image.height)
    factor = min(612 / w, 792 / h)
    width, height = w * factor, h * factor
    transforms = (
        (1, 0, 0, 1, 0, 0), (-1, 0, 0, 1, 1, 0), (-1, 0, 0, -1, 1, 1), (1, 0, 0, -1, 0, 1),
        (0, -1, -1, 0, 1, 1), (0, -1, 1, 0, 0, 1), (0, 1, 1, 0, 0, 0), (0, 1, -1, 0, 1, 0),
    )
    matrix = " ".join(f"{value * (width if i % 2 == 0 else height):.4f}"
                      for i, value in enumerate(transforms[image.orientation - 1]))
    page = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width:.4f} {height:.4f}] "
            "/Resources << /XObject << /Photo 4 0 R >> >> /Contents 5 0 R >>").encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        page,
        image.stream(),
        _stream(b"", f"q {matrix} cm /Photo Do Q".encode()),
    ]
    if image.alpha is not None:
        objects.append(Image(image.width, image.height, image.alpha, b"/DeviceGray",
                             _predictor(image.width, 1, image.bits), image.bits).stream())
    pdf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return bytes(pdf)

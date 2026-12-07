"""The data strip stacked above every training-video frame, and the Matroska
stream that carries it to FFmpeg beside the camera's own JPEG.

The strip is a barcode plus one line of text. The barcode is a grid of black
and white modules, ``COLUMNS`` across the full frame width and ``CODE_ROWS``
high, read row by row, most significant bit first. Every position in it is a
percentage, so it reads the same at any camera resolution and after the
video is scaled. :func:`decode` reads it back from a decoded frame.

Payload, big-endian::

    magic "SB", version u8, channel u8, pieces seen u8, pieces stored u8,
    camera frame seq u32, capture time f64 (Unix s),
    detection age i16 (ms the detection is older than the frame; 32767 none),
    then per piece: track i16 (-1 none), along i16 (% x100; -32768 none),
    x1 y1 x2 y2 u16 (% of frame width/height x100),
    then CRC-16/CCITT of everything before it.

Strips are built as NV12 so FFmpeg stacks them on the decoded frame without
converting either. Nothing here decodes or touches the camera image.
"""

from __future__ import annotations

import binascii
import struct
import time
from typing import Any, Iterable

import numpy as np

STRIP_VERSION = 1
COLUMNS = 320
CODE_ROWS = 6
TEXT_ROWS = 4
_MAGIC = b"SB"
_HEADER = struct.Struct(">2sBBBBIdh")
_PIECE = struct.Struct(">hhHHHH")
_NO_DETECTION = 32767
_NO_ALONG = -32768


def module_px(width: int) -> int:
    """Module height in pixels: even, so the strip keeps NV12's even height."""
    return max(2, round(width / COLUMNS / 2) * 2)


def strip_height(width: int) -> int:
    return (CODE_ROWS + TEXT_ROWS) * module_px(width)


def capacity() -> int:
    """How many pieces fit in one strip."""
    return (COLUMNS * CODE_ROWS // 8 - _HEADER.size - 2) // _PIECE.size


def _pct(value: float, total: float) -> int:
    return max(0, min(10_000, round(100.0 * value / total * 100))) if total > 0 else 0


def _clamp_i16(value: float) -> int:
    return max(-32767, min(32767, round(value)))


def piece_percentages(piece: dict[str, Any], frame_size: Iterable[int]) -> dict[str, Any]:
    """A piece's box as % of the frame and its % along the channel."""
    width, height = frame_size
    x1, y1, x2, y2 = piece["b"]
    return {
        "track": piece.get("track"),
        "along": piece.get("along"),
        "box": [_pct(x1, width) / 100, _pct(y1, height) / 100,
                _pct(x2, width) / 100, _pct(y2, height) / 100],
    }


def payload(*, channel_id: int, seq: int, t: float, detection: dict[str, Any] | None,
            width: int) -> tuple[bytes, list[dict[str, Any]]]:
    """Barcode bytes for one frame, and the pieces they hold (in %)."""
    pieces: list[dict[str, Any]] = []
    age = _NO_DETECTION
    if detection is not None:
        frame_size = detection.get("frame") or (width, 1)
        pieces = [piece_percentages(p, frame_size) for p in detection.get("pieces") or []]
        age = max(-32767, min(32766, round((t - float(detection["t"])) * 1000)))
    stored = pieces[:capacity()]
    data = bytearray(_HEADER.pack(_MAGIC, STRIP_VERSION, channel_id & 0xFF, min(len(pieces), 255),
                                  len(stored), seq & 0xFFFFFFFF, t, age))
    for piece in stored:
        track = piece["track"]
        along = piece["along"]
        data += _PIECE.pack(
            _clamp_i16(track) if track is not None else -1,
            _clamp_i16(along * 100) if along is not None else _NO_ALONG,
            *(round(value * 100) for value in piece["box"]),
        )
    data += struct.pack(">H", binascii.crc_hqx(bytes(data), 0xFFFF))
    return bytes(data), stored


def _text(channel_id: int, seq: int, t: float, age: int, pieces: list[dict[str, Any]], total: int) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
    parts = [f"C{channel_id} {stamp} #{seq}",
             "no detection" if age == _NO_DETECTION else f"det {age}ms old",
             f"{total} pcs"]
    for piece in pieces:
        x1, y1, x2, y2 = piece["box"]
        along = "--" if piece["along"] is None else f"{piece['along']:.1f}%"
        track = "?" if piece["track"] is None else piece["track"]
        parts.append(f"T{track} {along} @{(x1 + x2) / 2:.1f},{(y1 + y2) / 2:.1f}")
    return " | ".join(parts)


def render(*, channel_id: int, seq: int, t: float, detection: dict[str, Any] | None,
           width: int) -> tuple[bytes, list[dict[str, Any]]]:
    """One NV12 strip (``width`` x ``strip_height(width)``) and its pieces."""
    import cv2

    data, pieces = payload(channel_id=channel_id, seq=seq, t=t, detection=detection, width=width)
    module = module_px(width)
    height = strip_height(width)
    bits = np.unpackbits(np.frombuffer(data, np.uint8))
    grid = np.zeros(COLUMNS * CODE_ROWS, np.uint8)
    grid[:bits.size] = bits * 255
    grid = grid.reshape(CODE_ROWS, COLUMNS)
    luma = np.zeros((height, width), np.uint8)
    columns = np.arange(width) * COLUMNS // width
    luma[:CODE_ROWS * module] = np.repeat(grid[:, columns], module, axis=0)
    total = struct.unpack_from(">B", data, 4)[0]
    age = struct.unpack_from(">h", data, 18)[0]
    scale = TEXT_ROWS * module * 0.6 / 22
    cv2.putText(luma, _text(channel_id, seq, t, age, pieces, total),
                (module, height - module), cv2.FONT_HERSHEY_SIMPLEX, scale, 255,
                max(1, module // 4), cv2.LINE_AA)
    chroma = np.full((height // 2, width), 128, np.uint8)
    return luma.tobytes() + chroma.tobytes(), pieces


def decode(image: np.ndarray) -> dict[str, Any] | None:
    """Read the strip at the top of a decoded frame (BGR or grey, also after
    scaling the video proportionally). None when the CRC does not match."""
    luma = image if image.ndim == 2 else image[..., 1]
    width = luma.shape[1]
    # The code rows are the top 60% of the strip; sample each module's centre.
    module_h = strip_height(width) / (CODE_ROWS + TEXT_ROWS)
    rows = ((np.arange(CODE_ROWS) + 0.5) * module_h).astype(int)
    cols = ((np.arange(COLUMNS) + 0.5) * width / COLUMNS).astype(int)
    bits = (luma[np.ix_(rows, cols)] > 127).astype(np.uint8).reshape(-1)
    data = np.packbits(bits).tobytes()
    if data[:2] != _MAGIC:
        return None
    magic, version, channel, total, stored, seq, t, age = _HEADER.unpack_from(data)
    end = _HEADER.size + stored * _PIECE.size
    if end + 2 > len(data) or struct.unpack_from(">H", data, end)[0] != binascii.crc_hqx(data[:end], 0xFFFF):
        return None
    pieces = []
    for index in range(stored):
        track, along, x1, y1, x2, y2 = _PIECE.unpack_from(data, _HEADER.size + index * _PIECE.size)
        pieces.append({"track": None if track == -1 else track,
                       "along": None if along == _NO_ALONG else along / 100,
                       "box": [x1 / 100, y1 / 100, x2 / 100, y2 / 100]})
    return {"version": version, "channel": channel, "pieces_seen": total, "seq": seq, "t": t,
            "detection_age_ms": None if age == _NO_DETECTION else age, "pieces": pieces}


# --- Matroska --------------------------------------------------------------
# Just enough to hand FFmpeg the camera JPEG and its strip as two tracks with
# the same exact capture timestamp, so it pairs them frame for frame.

_TICKS_PER_S = 10_000  # 100 µs timestamp scale


def _size(n: int) -> bytes:
    length = 1
    while n >= (1 << (7 * length)) - 1:
        length += 1
    return ((1 << (7 * length)) | n).to_bytes(length, "big")


def _element(element_id: bytes, body: bytes) -> bytes:
    return element_id + _size(len(body)) + body


def _uint(element_id: bytes, value: int) -> bytes:
    return _element(element_id, value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big"))


def matroska_header(width: int, height: int) -> bytes:
    """EBML header and an open-ended segment: track 1 the camera's MJPEG,
    track 2 the NV12 strip of the same width."""
    ebml = _element(b"\x1a\x45\xdf\xa3", _uint(b"\x42\x86", 1) + _uint(b"\x42\xf7", 1)
                    + _uint(b"\x42\xf2", 4) + _uint(b"\x42\xf3", 8)
                    + _element(b"\x42\x82", b"matroska") + _uint(b"\x42\x87", 4) + _uint(b"\x42\x85", 2))
    info = _element(b"\x15\x49\xa9\x66", _uint(b"\x2a\xd7\xb1", 1_000_000_000 // _TICKS_PER_S))

    def track(number: int, codec: bytes, video: bytes) -> bytes:
        return _element(b"\xae", _uint(b"\xd7", number) + _uint(b"\x73\xc5", number) + _uint(b"\x83", 1)
                        + _element(b"\x86", codec) + _element(b"\xe0", video))

    tracks = _element(b"\x16\x54\xae\x6b", (
        track(1, b"V_MJPEG", _uint(b"\xb0", width) + _uint(b"\xba", height))
        + track(2, b"V_UNCOMPRESSED", _uint(b"\xb0", width) + _uint(b"\xba", strip_height(width))
                + _element(b"\x2e\xb5\x24", b"NV12"))
    ))
    return ebml + b"\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff" + info + tracks


def matroska_frame(seconds: float, jpeg: bytes, strip: bytes) -> bytes:
    """One cluster: the strip, then the JPEG, both at ``seconds`` after the
    segment's first frame."""
    blocks = b"".join(
        _element(b"\xa3", bytes([0x80 | number]) + b"\x00\x00\x80" + data)
        for number, data in ((2, strip), (1, jpeg))
    )
    return _element(b"\x1f\x43\xb6\x75", _uint(b"\xe7", max(0, round(seconds * _TICKS_PER_S))) + blocks)


def jpeg_size(jpeg: bytes) -> tuple[int, int] | None:
    """Width and height from a JPEG's frame header, without decoding it."""
    index = 2
    while index + 9 < len(jpeg):
        if jpeg[index] != 0xFF:
            return None
        marker = jpeg[index + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        length = int.from_bytes(jpeg[index + 2:index + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(jpeg[index + 5:index + 7], "big")
            width = int.from_bytes(jpeg[index + 7:index + 9], "big")
            return (width, height) if width and height else None
        index += 2 + length
    return None

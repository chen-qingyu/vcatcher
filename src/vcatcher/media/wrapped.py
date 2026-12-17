"""PNG-wrapped payloads used by some HLS providers.

The upstream answers manifest and segment requests with ``image/png`` bodies.
After ordinary (unused) PNG chunks the response carries a custom ``roUd``
chunk: one flags byte followed by the real manifest or MPEG-TS bytes. Bit 0
of the flags byte means the payload is zlib-compressed. The page's player
removes this layer in a response filter before handing bytes to Shaka.
"""

import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ROUD_CHUNK = b"roUd"
_FLAG_ZLIB = 1


def unwrap_png(data: bytes) -> bytes | None:  # noqa: PLR0911 - each return rejects a bad chunk shape
    """Return the payload of a ``roUd`` PNG chunk, or ``None`` if not wrapped.

    Malformed chunks, unsupported compression and missing payloads all look
    like ordinary (non-media) PNGs to callers, so they return ``None``.
    """
    if len(data) < len(PNG_SIGNATURE) or data[: len(PNG_SIGNATURE)] != PNG_SIGNATURE:
        return None
    position = len(PNG_SIGNATURE)
    while position + 8 <= len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        kind = data[position + 4 : position + 8]
        start = position + 8
        end = start + length
        if end + 4 > len(data):
            return None
        if kind == ROUD_CHUNK:
            if length < 1:
                return None
            flags = data[start]
            payload = data[start + 1 : end]
            if flags & _FLAG_ZLIB:
                try:
                    return zlib.decompress(payload)
                except zlib.error:
                    return None
            return payload
        position = end + 4
    return None

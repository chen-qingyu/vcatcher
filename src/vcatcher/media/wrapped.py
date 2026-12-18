"""PNG-wrapped payloads used by some HLS providers.

The upstream answers manifest and segment requests with ``image/png`` bodies.
After ordinary (unused) PNG chunks the response carries a custom ``roUd``
chunk: one flags byte followed by the real manifest or MPEG-TS bytes. Bit 0
of the flags byte means the payload is zlib-compressed. The page's player
removes this layer in a response filter before handing bytes to Shaka.

Decoding is incremental and bounded. Streaming segment downloads feed encoded
network chunks into :class:`PngPayloadDecoder` (or :func:`iter_unwrap_png`) and
write decoded chunks as they arrive, while :func:`unwrap_png` keeps the small
bytes-oriented API used for manifests.
"""

import zlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ROUD_CHUNK = b"roUd"
_FLAG_ZLIB = 1

#: Default cap on the encoded (PNG) body accepted from one response.
DEFAULT_MAX_ENCODED_BYTES = 64 * 1024 * 1024
#: Default cap on the decoded payload produced from one wrapped body.
DEFAULT_MAX_DECODED_BYTES = 128 * 1024 * 1024

#: Size of one zlib output slice and the default unit for :func:`unwrap_png`.
_CHUNK_SIZE = 64 * 1024
#: Decoded bytes returned by one :meth:`PngPayloadDecoder.feed` call. Callers
#: drain the remaining buffered input with repeated ``feed(b"")`` calls.
_FEED_OUTPUT_LIMIT = 1024 * 1024

_SIGNATURE_OR_HEADER = 8


class WrappedPngError(ValueError):
    """A PNG body looks wrapped but cannot be decoded safely."""


class WrappedPngTooLargeError(WrappedPngError):
    """An encoded or decoded wrapped PNG body exceeded its size limit."""


class PngPayloadDecoder:
    """Incrementally extract the ``roUd`` payload from encoded PNG chunks.

    ``feed`` consumes encoded bytes and returns decoded chunks; ``finish``
    validates that a payload which started was complete. Going over either size
    limit raises :class:`WrappedPngTooLargeError` instead of silently treating
    the body as an ordinary PNG.
    """

    def __init__(
        self,
        *,
        max_encoded_bytes: int | None = None,
        max_decoded_bytes: int | None = None,
    ) -> None:
        """Create a decoder with encoded/decoded byte limits."""
        self.max_encoded_bytes = DEFAULT_MAX_ENCODED_BYTES if max_encoded_bytes is None else max_encoded_bytes
        self.max_decoded_bytes = DEFAULT_MAX_DECODED_BYTES if max_decoded_bytes is None else max_decoded_bytes
        self._encoded = 0
        self._decoded = 0
        self._buffer = bytearray()
        self._stage = "signature"
        self._skip_remaining = 0
        self._raw_remaining = 0
        self._inflater: Any = None
        self._found = False
        self._done = False
        self._invalid = False

    @property
    def found(self) -> bool:
        """Return whether a ``roUd`` chunk was recognized."""
        return self._found

    @property
    def done(self) -> bool:
        """Return whether the decoded payload was produced completely."""
        return self._done

    @property
    def decoded_size(self) -> int:
        """Return how many decoded payload bytes were produced so far."""
        return self._decoded

    def feed(self, data: bytes) -> list[bytes]:
        """Consume encoded bytes and return the decoded payload ready now.

        Pass ``b""`` repeatedly while the returned list is non-empty to drain
        output paused at the per-call budget. An empty list means more encoded
        input is needed (or the payload has ended).
        """
        if data:
            self._encoded += len(data)
            if self._encoded > self.max_encoded_bytes:
                raise WrappedPngTooLargeError(
                    f"PNG 包装响应超过编码上限（{self.max_encoded_bytes} 字节）",
                )
            if not self._invalid and not self._done:
                self._buffer.extend(data)
        if self._invalid or self._done:
            return []
        output: list[bytes] = []
        self._pump(output, _FEED_OUTPUT_LIMIT)
        return output

    def finish(self) -> list[bytes]:
        """Drain buffered input and verify a started payload was complete."""
        if self._invalid:
            return []
        output: list[bytes] = []
        while self._pump(output, _FEED_OUTPUT_LIMIT):
            pass
        if self._done:
            return output
        if self._found and self._stage in {"flags", "raw", "zlib"}:
            raise WrappedPngError("roUd 负载不完整")
        return output

    def _pump(self, output: list[bytes], budget: int) -> int:  # noqa: C901, PLR0912, PLR0915 - one state per PNG field
        """Consume buffered input until output budget is reached or input is needed."""
        produced = 0
        while produced < budget and not self._done and not self._invalid:
            if self._stage in {"signature", "header"}:
                if len(self._buffer) < _SIGNATURE_OR_HEADER:
                    break
                header = bytes(self._buffer[:_SIGNATURE_OR_HEADER])
                del self._buffer[:_SIGNATURE_OR_HEADER]
                if self._stage == "signature":
                    if header != PNG_SIGNATURE:
                        self._invalid = True
                        break
                    self._stage = "header"
                    continue
                length = int.from_bytes(header[:4], "big")
                kind = header[4:8]
                if kind == ROUD_CHUNK:
                    if length < 1:
                        self._invalid = True
                        break
                    self._found = True
                    self._raw_remaining = length
                    self._stage = "flags"
                else:
                    self._stage = "skip"
                    self._skip_remaining = length + 4  # data followed by CRC
                continue
            if self._stage == "flags":
                if not self._buffer:
                    break
                flags = self._buffer[0]
                del self._buffer[:1]
                self._raw_remaining -= 1
                if flags & _FLAG_ZLIB:
                    self._inflater = zlib.decompressobj()
                    self._stage = "zlib"
                else:
                    self._stage = "raw"
                    if self._raw_remaining == 0:
                        self._done = True
                continue
            if self._stage == "skip":
                if not self._buffer:
                    break
                dropped = min(len(self._buffer), self._skip_remaining)
                del self._buffer[:dropped]
                self._skip_remaining -= dropped
                if self._skip_remaining:
                    break
                self._stage = "header"
                continue
            if self._stage == "raw":
                if not self._buffer:
                    break
                wanted = min(len(self._buffer), self._raw_remaining, budget - produced)
                chunk = bytes(self._buffer[:wanted])
                del self._buffer[:wanted]
                self._raw_remaining -= wanted
                self._decoded += wanted
                if self._decoded > self.max_decoded_bytes:
                    raise WrappedPngTooLargeError(
                        f"PNG 包装负载超过解码上限（{self.max_decoded_bytes} 字节）",
                    )
                output.append(chunk)
                produced += wanted
                if self._raw_remaining == 0:
                    self._done = True
                continue
            if self._stage == "zlib":
                if not self._buffer or self._inflater is None:
                    break
                produced += self._inflate(output, budget - produced)
                continue
        return produced

    def _inflate(self, output: list[bytes], budget: int) -> int:
        """Decompress buffered zlib input in bounded slices; return bytes produced."""
        if self._inflater is None:
            return 0
        produced = 0
        while produced < budget and self._buffer and not self._done:
            allowed = self.max_decoded_bytes - self._decoded
            if allowed < 0:
                raise WrappedPngTooLargeError(
                    f"PNG 包装负载超过解码上限（{self.max_decoded_bytes} 字节）",
                )
            max_length = min(_CHUNK_SIZE, budget - produced, allowed + 1)
            before_buffer = len(self._buffer)
            try:
                piece = self._inflater.decompress(bytes(self._buffer), max_length)
            except zlib.error as exc:
                raise WrappedPngError("roUd 压缩负载损坏") from exc
            if self._inflater.unconsumed_tail:
                self._buffer = bytearray(self._inflater.unconsumed_tail)
            else:
                self._buffer.clear()
            if piece:
                self._decoded += len(piece)
                if self._decoded > self.max_decoded_bytes:
                    raise WrappedPngTooLargeError(
                        f"PNG 包装负载超过解码上限（{self.max_decoded_bytes} 字节）",
                    )
                output.append(piece)
                produced += len(piece)
            if self._inflater.eof:
                self._done = True
                self._buffer.clear()
                break
            if not piece and len(self._buffer) == before_buffer:
                break
        return produced


def iter_unwrap_png(
    chunks: Iterable[bytes],
    *,
    max_encoded_bytes: int | None = None,
    max_decoded_bytes: int | None = None,
) -> Iterator[bytes]:
    """Yield decoded ``roUd`` payload chunks from an encoded PNG stream.

    Raises :class:`WrappedPngError` when the input is not a valid ``roUd`` PNG,
    is truncated/corrupt, or exceeds the configured encoded/decoded limits.
    """
    decoder = PngPayloadDecoder(
        max_encoded_bytes=max_encoded_bytes,
        max_decoded_bytes=max_decoded_bytes,
    )
    for chunk in chunks:
        pieces = decoder.feed(chunk)
        while pieces:
            yield from pieces
            pieces = [] if decoder.done else decoder.feed(b"")
    pieces = decoder.feed(b"")
    while pieces:
        yield from pieces
        pieces = decoder.feed(b"")
    yield from decoder.finish()
    if not decoder.found:
        raise WrappedPngError("PNG 响应没有 roUd 媒体负载")


def unwrap_png(
    data: bytes,
    *,
    max_encoded_bytes: int | None = None,
    max_decoded_bytes: int | None = None,
) -> bytes | None:
    """Return the payload of a ``roUd`` PNG chunk, or ``None`` if not wrapped.

    Malformed chunks, unsupported compression and missing payloads still look
    like ordinary (non-media) PNGs to callers and return ``None``. Exceeding the
    encoded/decoded limits raises :class:`WrappedPngTooLargeError` instead of
    letting a large wrapped body be mistaken for an ordinary PNG.
    """
    if len(data) < len(PNG_SIGNATURE) or data[: len(PNG_SIGNATURE)] != PNG_SIGNATURE:
        return None
    encoded_limit = DEFAULT_MAX_ENCODED_BYTES if max_encoded_bytes is None else max_encoded_bytes
    if len(data) > encoded_limit:
        raise WrappedPngTooLargeError(
            f"PNG 包装响应超过编码上限（{encoded_limit} 字节）",
        )
    try:
        return b"".join(
            iter_unwrap_png(
                (data,),
                max_encoded_bytes=encoded_limit,
                max_decoded_bytes=max_decoded_bytes,
            ),
        )
    except WrappedPngTooLargeError:
        raise
    except WrappedPngError:
        return None

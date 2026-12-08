"""AES-128 decryption for HLS segments (RFC 8216 §5.2).

``METHOD=AES-128`` encrypts whole segments with AES-CBC and PKCS#7 padding; the
key comes from the ``EXT-X-KEY`` URI and the IV is either declared there or is
the segment's media sequence number as a 128-bit big-endian integer.

This is *not* DRM: the key is served openly (usually behind the same cookies and
Referer as the segments), so decrypting is the expected behaviour of any player.
``SAMPLE-AES`` / ``SAMPLE-AES-CTR`` / ``SAMPLE-AES-CENC`` stay unsupported.
"""

import threading
from collections.abc import Callable
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .fsutil import replace_with_retry

# Plain-TS packets start with the sync byte; fMP4 segments start with a box.
_FMP4_BOXES = {b"ftyp", b"styp", b"moof", b"sidx", b"moov", b"emsg", b"mdat"}


class DecryptError(RuntimeError):
    """A segment could not be decrypted; the message is user-facing."""


def parse_iv(raw: str | None, sequence: int | None) -> bytes | None:
    """Return the 16-byte IV for a segment, or None when we cannot know it."""
    if raw:
        text = raw.strip()
        if text.lower().startswith("0x"):
            text = text[2:]
        try:
            data = bytes.fromhex(text)
        except ValueError as exc:
            raise DecryptError(f"非法的 IV：{raw!r}") from exc
        if len(data) != 16:
            raise DecryptError(f"IV 长度不正确（{len(data)} 字节，应为 16）")
        return data
    if sequence is not None and sequence >= 0:
        return int(sequence).to_bytes(16, "big")
    return None


def looks_plaintext(data: bytes) -> bool:
    """Cheap sniff used to tell an already-decrypted segment from ciphertext."""
    if not data:
        return False
    if data[0] == 0x47:  # TS sync byte
        return True
    return len(data) >= 8 and data[4:8] in _FMP4_BOXES


def decrypt_bytes(payload: bytes, key: bytes, iv: bytes) -> bytes:
    """AES-128-CBC decrypt one whole segment and strip PKCS#7 padding."""
    if len(key) != 16:
        raise DecryptError(f"密钥长度不正确（{len(key)} 字节，应为 16）")
    if len(iv) != 16:
        raise DecryptError(f"IV 长度不正确（{len(iv)} 字节，应为 16）")
    if not payload or len(payload) % 16:
        raise DecryptError(f"密文长度不是 16 的倍数（{len(payload)} 字节）")

    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(payload) + decryptor.finalize()

    pad = plain[-1]
    if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
        plain = plain[:-pad]
    elif not looks_plaintext(plain):
        # No valid padding and no recognisable container: the key is probably wrong.
        raise DecryptError("解密后数据无效（密钥或 IV 可能已过期）")
    return plain


class KeyRing:
    """Fetch and cache ``EXT-X-KEY`` keys for one task (thread-safe)."""

    def __init__(self, fetch: Callable[[str], bytes]) -> None:
        self._fetch = fetch
        self._keys: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def key(self, uri: str) -> bytes:
        # Hold the lock across the fetch: the key is tiny, and racing workers
        # would hammer the key endpoint on long playlists.
        with self._lock:
            cached = self._keys.get(uri)
            if cached is not None:
                return cached
            data = self._fetch(uri)
            if len(data) != 16:
                raise DecryptError(
                    f"密钥响应长度为 {len(data)} 字节（应为 16），可能已过期或无权限"
                )
            self._keys[uri] = data
            return data


def decrypt_file(source: Path, target: Path, key: bytes, iv: bytes) -> None:
    """Decrypt ``source`` into ``target`` atomically."""
    payload = source.read_bytes()
    plain = decrypt_bytes(payload, key, iv)
    temp = target.with_name(target.name + ".dec")
    temp.write_bytes(plain)
    replace_with_retry(temp, target)

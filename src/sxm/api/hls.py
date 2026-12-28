"""HLS playlist parsing and AES-128 segment decryption helpers."""

from __future__ import annotations

import re
from typing import NamedTuple

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# how far into a decrypted segment to look for the first adts frame
ADTS_SYNC_SCAN_LIMIT = 1024
# AES-128 block size, and two blocks: the tail `_last_plain_block` decrypts
AES_BLOCK_SIZE = 16
AES_TWO_BLOCKS = 32
# an adts frame's sync word: first byte 0xFF, second byte's top bits 0xF0
ADTS_SYNC_BYTE = 0xFF
ADTS_SYNC_MASK = 0xF0
# an adts header is 7 bytes, so a frame must be at least that long
ADTS_HEADER_BYTES = 7
# sample rates by the index an adts header carries, and samples per block
ADTS_SAMPLE_RATES = (
    96000,
    88200,
    64000,
    48000,
    44100,
    32000,
    24000,
    22050,
    16000,
    12000,
    11025,
    8000,
    7350,
)
ADTS_FRAME_SAMPLES = 1024

KEY_ID_RE = re.compile(r'URI="/key/([^"]+)"')
KEY_IV_RE = re.compile(r"IV=0x([0-9A-Fa-f]+)")
EXTINF_RE = re.compile(r"#EXTINF:([0-9.]+)")


class StreamSegment(NamedTuple):
    """
    One media segment of a served playlist, carrying the key line above it.

    `duration` is the segment's `#EXTINF` length in seconds when the
    playlist declares one.
    """

    seq: int
    uri: str
    key_id: str | None
    iv: bytes | None
    duration: float | None = None


def _segment_padding(last_block: bytes) -> int:
    """Read the PKCS#7 pad length from a plaintext's final block."""
    pad = last_block[-1] if last_block else 0
    if 0 < pad <= AES_BLOCK_SIZE and last_block[-pad:] == bytes([pad]) * pad:
        return pad
    return 0


def hls_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypts an AES-128-CBC media segment and strips PKCS7 padding."""
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()

    # padding is only stripped when it validates, so a segment that was not
    # padded keeps every byte
    pad = _segment_padding(plain[-AES_BLOCK_SIZE:])
    if pad:
        plain = plain[:-pad]
    return plain


def find_adts(data: bytes) -> int:
    """
    Find where a decrypted segment's audio starts.

    The first ADTS frame is only accepted once the frame it claims to have
    also carries a sync word, so ID3 tags and other lead-in bytes drop off.
    A frame ending exactly at the data's end is accepted without that
    second sync word: a short tail segment holds one lone frame. Returns 0
    when nothing validates, which stands for "keep everything".
    """
    limit = min(len(data) - ADTS_HEADER_BYTES, ADTS_SYNC_SCAN_LIMIT)

    for i in range(limit):
        if data[i] != ADTS_SYNC_BYTE or (data[i + 1] & 0xF6) != ADTS_SYNC_MASK:
            continue
        frame_len: int = (
            (data[i + 3] & 0x03) << 11 | data[i + 4] << 3 | (data[i + 5] & 0xE0) >> 5
        )
        next_frame = i + frame_len
        if frame_len < ADTS_HEADER_BYTES or next_frame > len(data):
            continue
        # a frame ending exactly at the data's end is the segment's last
        # one, so it has no second sync word to confirm it; accept it
        # rather than dropping a short tail segment whole
        if next_frame == len(data):
            return i
        if (
            data[next_frame] == ADTS_SYNC_BYTE
            and (data[next_frame + 1] & 0xF6) == ADTS_SYNC_MASK
        ):
            return i
    return 0


def adts_duration(data: bytes) -> float:
    """
    Measures the play time of a decrypted segment's ADTS audio in seconds.

    Counts the frames from the first one `find_adts` accepts and stops at
    the first byte that does not start a frame. Returns 0.0 for data with
    no frames.
    """
    position = find_adts(data)

    seconds: float = 0.0
    while position + ADTS_HEADER_BYTES <= len(data):
        if (
            data[position] != ADTS_SYNC_BYTE
            or (data[position + 1] & 0xF6) != ADTS_SYNC_MASK
        ):
            break
        rate_index: int = int(data[position + 2] >> 2) & 0x0F
        frame_len = (
            (data[position + 3] & 0x03) << 11
            | data[position + 4] << 3
            | (data[position + 5] & 0xE0) >> 5
        )
        if frame_len < ADTS_HEADER_BYTES or rate_index >= len(ADTS_SAMPLE_RATES):
            break
        # a frame carries one to four blocks of 1024 samples
        blocks: int = int(data[position + 6] & 0x03) + 1
        seconds += blocks * ADTS_FRAME_SAMPLES / float(ADTS_SAMPLE_RATES[rate_index])
        position += frame_len
    return seconds


def _decrypt_prefix(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypts the leading whole AES blocks of a ciphertext without its tail."""
    usable = len(data) - (len(data) % AES_BLOCK_SIZE)
    if usable <= 0:
        return b""
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(data[:usable])


def _last_plain_block(suffix: bytes, key: bytes) -> bytes | None:
    """Decrypts a ciphertext's final block from its last two blocks."""
    if len(suffix) < AES_TWO_BLOCKS:
        return None
    prev, last = suffix[-AES_TWO_BLOCKS:-AES_BLOCK_SIZE], suffix[-AES_BLOCK_SIZE:]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(prev)).decryptor()
    return decryptor.update(last) + decryptor.finalize()


def segment_audio_length(
    prefix: bytes, suffix: bytes, total_size: int, key: bytes, iv: bytes
) -> int | None:
    """
    Works out how many decrypted audio bytes one segment yields.

    `prefix` is the start of the encrypted segment (or the whole segment
    when it is short), `suffix` its tail, and `total_size` its encrypted
    length. Returns None when the probe cannot establish the length.
    """
    if total_size <= 0 or not prefix:
        return None

    if len(prefix) >= total_size:
        try:
            plain = hls_decrypt(prefix[:total_size], key, iv)
        except ValueError:
            return None
        audio = len(plain) - find_adts(plain)
    else:
        plain_prefix = _decrypt_prefix(prefix, key, iv)
        offset = find_adts(plain_prefix)
        block = _last_plain_block(suffix, key)
        if block is None:
            return None
        audio = (total_size - _segment_padding(block)) - offset

    return audio if audio > 0 else None


def decrypt_segment(segment: StreamSegment, data: bytes, key: bytes) -> bytes:
    """
    Decrypts one encrypted segment into its raw ADTS audio.

    Uses the segment's explicit IV, falling back to the media sequence
    number the HLS spec derives it from when the key line leaves it out,
    and drops non-audio lead-in before the first ADTS frame. Raises
    ValueError when the segment cannot be decrypted.
    """
    # without an explicit IV the hls spec derives it from the media

    # sequence number
    iv = segment.iv if segment.iv is not None else segment.seq.to_bytes(16, "big")
    plain = hls_decrypt(data, key, iv)
    return plain[find_adts(plain) :]


def parse_stream_playlist(text: str) -> list[StreamSegment]:
    """
    Collect a served playlist's segments in play order.

    Each segment carries the `#EXT-X-KEY` line above it; a key line without
    an `IV` leaves it to the caller, which then derives it from the segment's
    media sequence number the way the HLS spec tells players to. An
    `#EXTINF` duration line, when present, is attached to the segment below
    it and the next segment starts without one.
    """
    seq = 0

    key_id: str | None = None
    iv: bytes | None = None
    duration: float | None = None
    segments: list[StreamSegment] = []

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-KEY:"):
            match = KEY_ID_RE.search(line)
            key_id = str(match.group(1)) if match is not None else None
            match = KEY_IV_RE.search(line)
            if match is None:
                iv = None
            else:
                iv = bytes.fromhex(f"{int(match.group(1), 16):032x}")
        elif line.startswith("#EXTINF:"):
            match = EXTINF_RE.match(line)
            if match is not None:
                try:
                    duration = float(match.group(1))
                except ValueError:
                    duration = None
        elif not line.startswith("#"):
            segments.append(StreamSegment(seq, line, key_id, iv, duration))
            duration = None
            seq += 1

    return segments

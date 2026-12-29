"""Tests for the HLS playlist parsing and AES-128 decryption helpers."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from sxm.api.hls import (
    AES_BLOCK_SIZE,
    AES_TWO_BLOCKS,
    StreamSegment,
    _decrypt_prefix,
    _last_plain_block,
    _segment_padding,
    adts_duration,
    decrypt_segment,
    find_adts,
    hls_decrypt,
    parse_stream_playlist,
    segment_audio_length,
)

STREAM_KEY = bytes(range(16))
STREAM_IV = bytes(range(16, 32))


def adts_frames(count: int, frame_len: int = 400, rate_index: int = 4) -> bytes:
    """Build ADTS frames for a test segment."""
    header = bytearray([0xFF, 0xF1, 0x50, 0x80, 0x00, 0x1F, 0xFC])
    # byte 2 carries the sample-rate index in bits 6..3; 0x50 is 44.1 kHz
    header[2] = (header[2] & 0xF3) | (rate_index << 2)
    header[3] = (header[3] & 0xFC) | ((frame_len >> 11) & 0x03)
    header[4] = (frame_len >> 3) & 0xFF
    header[5] = (header[5] & 0x1F) | ((frame_len & 0x07) << 5)
    return (bytes(header) + b"\x00" * (frame_len - 7)) * count


def encrypt_segment(payload: bytes, iv: bytes = STREAM_IV) -> bytes:
    """Encrypt a segment payload for a test playlist."""
    pad = 16 - len(payload) % 16
    encryptor = Cipher(algorithms.AES(STREAM_KEY), modes.CBC(iv)).encryptor()
    return encryptor.update(payload + bytes([pad]) * pad) + encryptor.finalize()


def test_segment_padding_reads_a_valid_pad() -> None:
    """Test _segment_padding reading a valid pad length."""
    assert _segment_padding(b"\x00" * 14 + b"\x02\x02") == 2


def test_segment_padding_rejects_an_invalid_pad() -> None:
    """Test _segment_padding rejecting an invalid pad length."""
    assert _segment_padding(b"\x00" * 15 + b"\x11") == 0
    assert _segment_padding(b"\x00" * 15 + b"\x00") == 0
    assert _segment_padding(b"") == 0


def test_hls_decrypt_strips_pkcs7_padding() -> None:
    """Test hls_decrypt stripping PKCS7 padding."""
    payload = adts_frames(1)
    ciphertext = encrypt_segment(payload)

    assert hls_decrypt(ciphertext, STREAM_KEY, STREAM_IV) == payload


def test_hls_decrypt_keeps_unpadded_bytes() -> None:
    """Test hls_decrypt keeping bytes that do not validate as padding."""
    payload = b"\x00" * AES_BLOCK_SIZE
    ciphertext = encrypt_segment(payload)

    assert hls_decrypt(ciphertext, STREAM_KEY, STREAM_IV) == payload


def test_hls_decrypt_keeps_a_zero_last_byte() -> None:
    """Test hls_decrypt keeping a final block whose last byte is zero."""
    # a last byte of 0 is not a PKCS#7 pad length, so the block stays whole
    payload = b"\x00" * (AES_BLOCK_SIZE - 1)
    encryptor = Cipher(algorithms.AES(STREAM_KEY), modes.CBC(STREAM_IV)).encryptor()
    ciphertext = encryptor.update(payload + b"\x00") + encryptor.finalize()

    assert hls_decrypt(ciphertext, STREAM_KEY, STREAM_IV) == payload + b"\x00"


def test_find_adts_returns_zero_for_audio_at_start() -> None:
    """Test find_adts returning zero when audio starts at the first byte."""
    assert find_adts(adts_frames(3)) == 0


def test_find_adts_skips_lead_in_bytes() -> None:
    """Test find_adts skipping lead-in bytes before the first frame."""
    lead_in = b"ID3" + b"\x00" * 49
    data = lead_in + adts_frames(3)

    assert find_adts(data) == len(lead_in)


def test_find_adts_returns_zero_without_frames() -> None:
    """Test find_adts returning zero on data without ADTS frames."""
    assert find_adts(b"\x00" * 200) == 0


def test_find_adts_accepts_a_lone_frame_at_the_end() -> None:
    """Test find_adts accepting a lone frame ending at the data's end."""
    lead_in = b"ID3" + b"\x00" * 49
    data = lead_in + adts_frames(1)

    assert find_adts(data) == len(lead_in)


def test_find_adts_skips_a_short_frame_claim() -> None:
    """Test find_adts skipping a sync word claiming a frame shorter than a header."""
    # a sync word whose length field claims 3 bytes cannot hold a 7-byte
    # header, so the finder keeps scanning for the next frame
    short = bytearray([0xFF, 0xF1, 0x50, 0x00, 0x00, 0x60, 0xFC])
    data = bytes(short) + adts_frames(2)

    assert find_adts(data) == len(short)


def test_adts_duration_counts_a_lone_frame() -> None:
    """Test adts_duration counting a lone frame after lead-in bytes."""
    lead_in = b"ID3" + b"\x00" * 49
    data = lead_in + adts_frames(1)

    assert adts_duration(data) == pytest.approx(1024 / 44100)


def test_adts_duration_returns_zero_without_frames() -> None:
    """Test adts_duration returning zero on data without ADTS frames."""
    assert adts_duration(b"\x00" * 200) == 0.0


def test_adts_duration_breaks_on_an_unknown_rate_index() -> None:
    """Test adts_duration breaking on a frame with an unknown rate index."""
    data = adts_frames(1, rate_index=15)

    assert adts_duration(data) == 0.0


def test_adts_duration_breaks_on_a_short_frame_claim() -> None:
    """Test adts_duration breaking on a frame claiming less than a header."""
    short = bytearray([0xFF, 0xF1, 0x50, 0x00, 0x00, 0x60, 0xFC])

    assert adts_duration(bytes(short)) == 0.0


def test_decrypt_prefix_returns_empty_below_a_block() -> None:
    """Test _decrypt_prefix returning empty bytes below a whole AES block."""
    assert _decrypt_prefix(b"\x00" * 8, STREAM_KEY, STREAM_IV) == b""


def test_decrypt_prefix_decrypts_whole_blocks_only() -> None:
    """Test _decrypt_prefix decrypting only whole AES blocks."""
    plain = b"\x00" * (AES_BLOCK_SIZE * 2) + b"tail"
    ciphertext = encrypt_segment(plain)

    assert (
        len(_decrypt_prefix(ciphertext[:40], STREAM_KEY, STREAM_IV))
        == AES_BLOCK_SIZE * 2
    )


def test_last_plain_block_returns_none_below_two_blocks() -> None:
    """Test _last_plain_block returning None below two AES blocks."""
    assert _last_plain_block(b"\x00" * (AES_TWO_BLOCKS - 1), STREAM_KEY) is None


def test_last_plain_block_decrypts_the_final_block() -> None:
    """Test _last_plain_block decrypting the final block from its pair."""
    plain = b"\x00" * AES_BLOCK_SIZE + bytes([16]) * 16
    ciphertext = encrypt_segment(plain)

    assert _last_plain_block(ciphertext, STREAM_KEY) == bytes([16]) * 16


def test_segment_audio_length_returns_none_for_non_positive_size() -> None:
    """Test segment_audio_length returning None for a non-positive size."""
    assert (
        segment_audio_length(b"\x00" * 16, b"\x00" * 32, 0, STREAM_KEY, STREAM_IV)
        is None
    )


def test_find_adts_skips_a_frame_without_a_second_sync_word() -> None:
    """Test find_adts skipping a frame whose next bytes hold no sync word."""
    data = adts_frames(1) + b"\x00" * 50

    assert find_adts(data) == 0


def test_segment_audio_length_returns_none_for_an_empty_prefix() -> None:
    """Test segment_audio_length returning None for an empty prefix."""
    assert segment_audio_length(b"", b"\x00" * 32, 32, STREAM_KEY, STREAM_IV) is None


def test_segment_audio_length_measures_a_short_segment() -> None:
    """Test segment_audio_length measuring a segment the prefix covers."""
    payload = adts_frames(1)
    ciphertext = encrypt_segment(payload)

    assert segment_audio_length(
        ciphertext, ciphertext, len(ciphertext), STREAM_KEY, STREAM_IV
    ) == len(payload)


def test_segment_audio_length_measures_a_long_segment() -> None:
    """Test segment_audio_length measuring a segment the prefix does not cover."""
    payload = adts_frames(4)
    ciphertext = encrypt_segment(payload)
    prefix = ciphertext[: AES_BLOCK_SIZE * 2]

    assert segment_audio_length(
        prefix, ciphertext[-AES_TWO_BLOCKS:], len(ciphertext), STREAM_KEY, STREAM_IV
    ) == len(payload)


def test_segment_audio_length_returns_none_on_a_misaligned_short_segment() -> None:
    """Test segment_audio_length returning None when the short prefix misaligns."""
    payload = adts_frames(1)
    ciphertext = encrypt_segment(payload)

    assert (
        segment_audio_length(ciphertext, ciphertext, 20, STREAM_KEY, STREAM_IV) is None
    )


def test_segment_audio_length_returns_none_when_suffix_is_short() -> None:
    """Test segment_audio_length returning None when the suffix holds no pair."""
    payload = adts_frames(2)
    ciphertext = encrypt_segment(payload)
    prefix = ciphertext[: AES_BLOCK_SIZE * 2]

    assert (
        segment_audio_length(
            prefix, ciphertext[-AES_BLOCK_SIZE:], len(ciphertext), STREAM_KEY, STREAM_IV
        )
        is None
    )


def test_decrypt_segment_derives_iv_from_sequence() -> None:
    """Test decrypt_segment deriving the IV from the sequence number."""
    payload = adts_frames(1)
    seq = 7
    ciphertext = encrypt_segment(payload, seq.to_bytes(16, "big"))

    segment = StreamSegment(seq, "seg.aac", "key", None)

    assert decrypt_segment(segment, ciphertext, STREAM_KEY) == payload


def test_decrypt_segment_uses_explicit_iv() -> None:
    """Test decrypt_segment using the explicit IV of the segment."""
    payload = adts_frames(1)
    ciphertext = encrypt_segment(payload, STREAM_IV)

    segment = StreamSegment(0, "seg.aac", "key", STREAM_IV)

    assert decrypt_segment(segment, ciphertext, STREAM_KEY) == payload


def test_parse_stream_playlist_collects_segments() -> None:
    """Test parse_stream_playlist collecting segments with key and duration."""
    text = (
        "#EXTM3U\n"
        "#EXT-X-MEDIA-SEQUENCE:100\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="/key/abc",IV=0x000102030405060708090a0b0c0d0e0f\n'
        "#EXTINF:9.009,\n"
        "seg0.aac\n"
        "#EXTINF:9.009,\n"
        "seg1.aac\n"
    )

    segments = parse_stream_playlist(text)

    assert len(segments) == 2
    first, second = segments
    assert first.seq == 100
    assert first.uri == "seg0.aac"
    assert first.key_id == "abc"
    assert first.iv == bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    assert first.duration == pytest.approx(9.009)
    assert second.seq == 101
    assert second.uri == "seg1.aac"
    assert second.key_id == "abc"
    assert second.duration == pytest.approx(9.009)


def test_parse_stream_playlist_key_line_without_iv() -> None:
    """Test parse_stream_playlist leaving the IV to the sequence number."""
    text = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="/key/xyz"\nseg0.aac\n'

    segments = parse_stream_playlist(text)

    assert len(segments) == 1
    assert segments[0].key_id == "xyz"
    assert segments[0].iv is None
    assert segments[0].duration is None


def test_parse_stream_playlist_key_line_without_uri() -> None:
    """Test parse_stream_playlist with a key line without a key URI."""
    text = "#EXTM3U\n#EXT-X-KEY:METHOD=NONE\nseg0.aac\n"

    segments = parse_stream_playlist(text)

    assert len(segments) == 1
    assert segments[0].key_id is None


def test_parse_stream_playlist_duration_only_attaches_to_next_segment() -> None:
    """Test parse_stream_playlist attaching a duration to the next segment only."""
    text = "#EXTM3U\n#EXTINF:9.009,\nseg0.aac\nseg1.aac\n"

    segments = parse_stream_playlist(text)

    assert segments[0].duration == pytest.approx(9.009)
    assert segments[1].duration is None


def test_parse_stream_playlist_extinf_without_a_matching_value() -> None:
    """Test parse_stream_playlist with an #EXTINF line the regex misses."""
    text = "#EXTM3U\n#EXTINF:abc,\nseg0.aac\n"

    segments = parse_stream_playlist(text)

    assert len(segments) == 1
    assert segments[0].duration is None


def test_parse_stream_playlist_invalid_extinf_keeps_duration_none() -> None:
    """Test parse_stream_playlist with an invalid #EXTINF value."""
    # the EXTINF regex matches only digits and dots, so a float() failure
    # needs a dot-only value like `.`
    text = "#EXTM3U\n#EXTINF:.,\nseg0.aac\n"

    segments = parse_stream_playlist(text)

    assert len(segments) == 1
    assert segments[0].duration is None

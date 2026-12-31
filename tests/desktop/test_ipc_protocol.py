import struct

import pytest

from sentinel.desktop.ipc_protocol import (
    IPCFrameError,
    MAX_FRAME_BYTES,
    decode_frame,
    encode_frame,
)


def test_frame_round_trip_preserves_unicode_and_nested_values():
    message = {"version": 1, "type": "navigation", "data": {"view": "設定"}}

    assert decode_frame(encode_frame(message)) == message


def test_encode_rejects_non_mapping_payload():
    with pytest.raises(TypeError):
        encode_frame(["not", "an", "object"])


def test_encode_rejects_payload_over_limit():
    with pytest.raises(IPCFrameError):
        encode_frame({"data": "x" * MAX_FRAME_BYTES})


def test_encode_rejects_non_json_and_non_finite_values():
    with pytest.raises(IPCFrameError):
        encode_frame({"value": object()})
    with pytest.raises(IPCFrameError):
        encode_frame({"value": float("nan")})


def test_decode_rejects_short_header_and_truncated_payload():
    with pytest.raises(IPCFrameError):
        decode_frame(bytes((0, 0)))
    with pytest.raises(IPCFrameError):
        decode_frame(struct.pack("!I", 5) + b"{}")


def test_decode_rejects_oversized_and_zero_length_frames():
    with pytest.raises(IPCFrameError):
        decode_frame(struct.pack("!I", 0))
    with pytest.raises(IPCFrameError):
        decode_frame(struct.pack("!I", MAX_FRAME_BYTES + 1))


def test_decode_rejects_trailing_bytes_and_non_object_json():
    payload = b"{}"
    frame = struct.pack("!I", len(payload)) + payload
    with pytest.raises(IPCFrameError):
        decode_frame(frame + b"x")

    payload = b"[]"
    with pytest.raises(IPCFrameError):
        decode_frame(struct.pack("!I", len(payload)) + payload)


def test_decode_rejects_duplicate_keys_and_non_finite_numbers():
    for payload in (b'{"x":1,"x":2}', b'{"x":NaN}'):
        with pytest.raises(IPCFrameError):
            decode_frame(struct.pack("!I", len(payload)) + payload)


def test_decode_rejects_invalid_utf8_and_invalid_json():
    for payload in (bytes((255,)), b"{"):
        with pytest.raises(IPCFrameError):
            decode_frame(struct.pack("!I", len(payload)) + payload)

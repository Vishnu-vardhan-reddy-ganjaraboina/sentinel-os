import struct  # noqa: I001

import pytest

from sentinel.desktop.ipc_protocol import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    IPCFrameError,
    decode_frame,
    encode_frame,
    receive_frame,
    send_frame,
    validate_message,
)  # noqa: I001


_DEFAULT_PAYLOAD = object()


def envelope(payload=_DEFAULT_PAYLOAD, **overrides):
    message = {
        "version": PROTOCOL_VERSION,
        "request_id": "req-001",
        "type": "request",
        "payload": {} if payload is _DEFAULT_PAYLOAD else payload,
    }
    message.update(overrides)
    return message


def raw_frame(payload: bytes) -> bytes:
    return struct.pack("!I", len(payload)) + payload


def test_frame_round_trip_preserves_unicode_and_nested_values():
    message = envelope({"view": "設定", "flags": [True, False]})

    assert decode_frame(encode_frame(message)) == message


def test_validate_rejects_missing_and_unknown_envelope_fields():
    with pytest.raises(IPCFrameError):
        validate_message({"version": 1})
    with pytest.raises(IPCFrameError):
        validate_message(envelope(extra=True))


@pytest.mark.parametrize("version", [0, 2, True, "1", None])
def test_validate_rejects_unsupported_protocol_versions(version):
    with pytest.raises(IPCFrameError):
        validate_message(envelope(version=version))


@pytest.mark.parametrize("request_id", ["", "a" * 129, "bad id", "bad\\tvalue", "é"])
def test_validate_rejects_invalid_request_ids(request_id):
    with pytest.raises(IPCFrameError):
        validate_message(envelope(request_id=request_id))


@pytest.mark.parametrize("message_type", ["", "hello", "REQUEST", None, 1])
def test_validate_rejects_unknown_message_types(message_type):
    with pytest.raises(IPCFrameError):
        validate_message(envelope(type=message_type))


def test_validate_requires_object_payload():
    for payload in (None, [], "text", 1):
        with pytest.raises(IPCFrameError):
            validate_message(envelope(payload))


def test_encode_rejects_non_mapping_and_non_json_payload_values():
    with pytest.raises(IPCFrameError):
        encode_frame(["not", "an", "object"])
    with pytest.raises(IPCFrameError):
        encode_frame(envelope({"value": object()}))
    with pytest.raises(IPCFrameError):
        encode_frame(envelope({"value": float("nan")}))


def test_encode_rejects_payload_over_limit():
    with pytest.raises(IPCFrameError):
        encode_frame(envelope({"data": "x" * MAX_FRAME_BYTES}))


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


def test_decode_rejects_trailing_bytes():
    frame = encode_frame(envelope())
    with pytest.raises(IPCFrameError):
        decode_frame(frame + b"x")


def test_decode_rejects_non_object_json_and_duplicate_keys():
    for payload in (b"[]", b'{"version":1,"version":1}'):
        with pytest.raises(IPCFrameError):
            decode_frame(raw_frame(payload))


def test_decode_rejects_invalid_utf8_json_and_non_finite_numbers():
    for payload in (bytes((255,)), b"{", b'{"x":NaN}'):
        with pytest.raises(IPCFrameError):
            decode_frame(raw_frame(payload))


class FragmentedStream:
    def __init__(self, data: bytes, fragment_size: int = 2):
        self.data = data
        self.fragment_size = fragment_size
        self.sent = b""

    def recv(self, size: int) -> bytes:
        take = min(size, self.fragment_size, len(self.data))
        chunk, self.data = self.data[:take], self.data[take:]
        return chunk

    def sendall(self, data: bytes) -> None:
        self.sent += data


def test_receive_frame_handles_fragmented_stream_reads():
    message = envelope({"action": "navigate"})
    stream = FragmentedStream(encode_frame(message), fragment_size=1)

    assert receive_frame(stream) == message


def test_receive_frame_rejects_early_stream_close():
    stream = FragmentedStream(struct.pack("!I", 10) + b"{}", fragment_size=2)
    with pytest.raises(IPCFrameError):
        receive_frame(stream)


def test_send_frame_writes_one_complete_frame():
    stream = FragmentedStream(b"")
    message = envelope({"action": "navigate"})

    send_frame(stream, message)

    assert decode_frame(stream.sent) == message

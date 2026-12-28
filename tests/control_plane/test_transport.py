from __future__ import annotations

from typing import Any, cast

import pytest

from sentinel.control import ControlProtocolError
from sentinel.control_plane.commands import KernelCommand
from sentinel.control_plane.context import ControlContext
from sentinel.control_plane.request import ControlRequest
from sentinel.control_plane.result import ControlResult
from sentinel.control_plane.transport import ControlPlaneProtocol


def create_context() -> ControlContext:
    return ControlContext(
        caller_id="test-user",
        caller_type="cli",
        metadata={"source": "test"},
    )


def create_request() -> ControlRequest:
    return ControlRequest(
        command=KernelCommand.SERVICE_STATUS,
        context=create_context(),
        data={"service": "memory"},
    )


def create_result() -> ControlResult:
    return ControlResult(
        success=True,
        command=KernelCommand.SERVICE_STATUS.value,
        data={"service": "memory"},
    )


def test_encode_request_returns_newline_delimited_json() -> None:
    request = create_request()

    encoded = ControlPlaneProtocol.encode_request(request)

    assert encoded.endswith(b"\n")
    assert b'"version":1' in encoded
    assert b'"type":"request"' in encoded
    assert b'"command":"service.status"' in encoded


def test_decode_request_round_trips() -> None:
    request = create_request()

    encoded = ControlPlaneProtocol.encode_request(request)
    decoded = ControlPlaneProtocol.decode_request(encoded)

    assert decoded == request


def test_decode_request_accepts_string() -> None:
    request = create_request()

    encoded = ControlPlaneProtocol.encode_request(request).decode()
    decoded = ControlPlaneProtocol.decode_request(encoded)

    assert decoded == request


def test_session_token_authentication_round_trips_without_serialized_identity() -> None:
    token = "session-id.secret-token"
    encoded = ControlPlaneProtocol.encode_request(
        create_request(),
        session_token=token,
    )

    decoded, authentication = ControlPlaneProtocol.decode_authenticated_request(
        encoded,
    )

    assert authentication == token
    assert decoded.context.authenticated_identity is None
    assert decoded.context.session_id is None


def test_protocol_rejects_ambiguous_authentication_envelope() -> None:
    payload = (
        b'{"version":1,"type":"request","command":"service.list",'
        b'"context":{"caller_id":"x","caller_type":"api"},'
        b'"data":{},"auth":{"session_token":"a.b",'
        b'"username":"u","secret":"s"}}'
    )

    with pytest.raises(ControlProtocolError, match="invalid session token"):
        ControlPlaneProtocol.decode_authenticated_request(payload)


def test_encode_response_returns_newline_delimited_json() -> None:
    result = create_result()

    encoded = ControlPlaneProtocol.encode_response(result)

    assert encoded.endswith(b"\n")
    assert b'"version":1' in encoded
    assert b'"type":"response"' in encoded
    assert b'"success":true' in encoded


def test_decode_response_round_trips() -> None:
    result = create_result()

    encoded = ControlPlaneProtocol.encode_response(result)
    decoded = ControlPlaneProtocol.decode_response(encoded)

    assert decoded == result


def test_decode_response_accepts_string() -> None:
    result = create_result()

    encoded = ControlPlaneProtocol.encode_response(result).decode()
    decoded = ControlPlaneProtocol.decode_response(encoded)

    assert decoded == result


@pytest.mark.parametrize(
    "message",
    [
        b"",
        b"not json",
        b"[]",
        b"{}",
        (
            b'{"version":999,"type":"request",'
            b'"command":"service.list","context":{},"data":{}}'
        ),
        (
            b'{"version":1,"type":"response",'
            b'"success":"yes","data":{}}'
        ),
        (
            b'{"version":1,"type":"request",'
            b'"command":"invalid","context":{},"data":{}}'
        ),
    ],
)
def test_decode_rejects_invalid_messages(
    message: bytes,
) -> None:
    with pytest.raises(ControlProtocolError):
        if b'"type":"response"' in message:
            ControlPlaneProtocol.decode_response(message)
        else:
            ControlPlaneProtocol.decode_request(message)


def test_decode_request_rejects_missing_context() -> None:
    message = (
        b'{"version":1,"type":"request",'
        b'"command":"service.list","data":{}}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="context",
    ):
        ControlPlaneProtocol.decode_request(message)


def test_decode_request_rejects_invalid_context() -> None:
    message = (
        b'{"version":1,"type":"request",'
        b'"command":"service.list",'
        b'"context":"invalid","data":{}}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="context",
    ):
        ControlPlaneProtocol.decode_request(message)


def test_decode_request_rejects_non_mapping_data() -> None:
    message = (
        b'{"version":1,"type":"request",'
        b'"command":"service.status",'
        b'"context":{"caller_id":"user","caller_type":"cli"},'
        b'"data":[]}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="dictionary",
    ):
        ControlPlaneProtocol.decode_request(message)


def test_decode_response_rejects_non_boolean_success() -> None:
    message = (
        b'{"version":1,"type":"response",'
        b'"success":"yes","command":"service.list",'
        b'"data":{}}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="boolean",
    ):
        ControlPlaneProtocol.decode_response(message)


def test_decode_response_rejects_non_mapping_data() -> None:
    message = (
        b'{"version":1,"type":"response",'
        b'"success":true,"command":"service.list",'
        b'"data":[]}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="dictionary",
    ):
        ControlPlaneProtocol.decode_response(message)


def test_decode_response_rejects_failure_without_error() -> None:
    message = (
        b'{"version":1,"type":"response",'
        b'"success":false,"command":"service.list",'
        b'"data":{}}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="error",
    ):
        ControlPlaneProtocol.decode_response(message)


def test_decode_response_rejects_success_with_error() -> None:
    message = (
        b'{"version":1,"type":"response",'
        b'"success":true,"command":"service.list",'
        b'"data":{},"error":"unexpected"}\n'
    )

    with pytest.raises(
        ControlProtocolError,
        match="error",
    ):
        ControlPlaneProtocol.decode_response(message)


def test_request_data_is_isolated() -> None:
    request = create_request()

    encoded = ControlPlaneProtocol.encode_request(request)
    decoded = ControlPlaneProtocol.decode_request(encoded)

    cast(dict[str, Any], decoded.data)["service"] = "execution"

    assert request.data["service"] == "memory"


def test_protocol_commands_are_serialized_by_value() -> None:
    for command in KernelCommand:
        context = create_context()

        request = ControlRequest(
            command=command,
            context=context,
            data=(
                {"service": "memory"}
                if command
                in {
                    KernelCommand.SERVICE_STATUS,
                    KernelCommand.SERVICE_START,
                    KernelCommand.SERVICE_STOP,
                    KernelCommand.SERVICE_RESTART,
                }
                else {}
            ),
        )

        encoded = ControlPlaneProtocol.encode_request(request)

        assert command.value.encode() in encoded

def test_response_round_trips_audit_error() -> None:
    result = ControlResult(
        success=True,
        command=KernelCommand.SERVICE_STATUS.value,
        data={"service": "memory"},
        audit_error="Audit database unavailable",
    )

    encoded = ControlPlaneProtocol.encode_response(result)
    decoded = ControlPlaneProtocol.decode_response(encoded)

    assert decoded == result
    assert decoded.success is True
    assert decoded.audit_error == "Audit database unavailable"


def test_authenticated_request_round_trips_credentials() -> None:
    from sentinel.security.credentials import SecurityCredentials

    request = create_request()
    credentials = SecurityCredentials("admin", "test-secret")

    encoded = ControlPlaneProtocol.encode_request(
        request,
        credentials=credentials,
    )

    decoded_request, decoded_credentials = (
        ControlPlaneProtocol.decode_authenticated_request(encoded)
    )

    assert decoded_request == request
    assert decoded_credentials == credentials


def test_authenticated_request_keeps_credentials_separate_from_context() -> None:
    import json

    from sentinel.security.credentials import SecurityCredentials

    request = create_request()
    credentials = SecurityCredentials("admin", "test-secret")

    encoded = ControlPlaneProtocol.encode_request(
        request,
        credentials=credentials,
    )
    payload = json.loads(encoded)

    assert payload["auth"] == {
        "username": "admin",
        "secret": "test-secret",
    }
    assert payload["context"]["caller_id"] == request.context.caller_id


def test_authenticated_request_rejects_malformed_credentials() -> None:
    import json

    from sentinel.control import ControlProtocolError

    payload = {
        "version": ControlPlaneProtocol.VERSION,
        "type": "request",
        "command": KernelCommand.SYSTEM_HEALTH.value,
        "context": {
            "caller_id": "test-client",
            "caller_type": "cli",
        },
        "data": {},
        "auth": {
            "username": "admin",
        },
    }

    with pytest.raises(ControlProtocolError):
        ControlPlaneProtocol.decode_authenticated_request(
            json.dumps(payload)
        )

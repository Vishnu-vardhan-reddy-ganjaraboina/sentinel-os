from sentinel.api.constants import HTTPMethod
from sentinel.api.request import APIRequest
from sentinel.desktop.gateway import DesktopAPIGateway
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.ui.service import UIService
from sentinel.ui.view import UIView


def make_gateway(
    *, grant_read: bool = True, grant_write: bool = True,
    grant_execute: bool = False,
):
    security = SecurityManager()
    identity = SecurityIdentity("desktop-owner", "Desktop Owner", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("desktop-owner", "test-only-secret"),
    )
    if grant_read:
        security.grant(Role.USER, Permission.READ)
    if grant_write:
        security.grant(Role.USER, Permission.WRITE)
    if grant_execute:
        security.grant(Role.USER, Permission.EXECUTE)
    session = security.create_session_for_identity(identity, ttl_seconds=300)

    ui = UIService()
    ui.add_view(UIView("home"))
    ui.add_view(UIView("settings"))
    ui.activate_view("home")
    return DesktopAPIGateway(security, ui), session, ui


def request(method, path, token=None, body=None):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return APIRequest(path, method, headers=headers, body=body)


def test_navigation_requires_authentication():
    gateway, _session, _ui = make_gateway()

    response = gateway.handle(request(HTTPMethod.GET, gateway.NAVIGATION_PATH))

    assert response.status_code == 401
    assert response.body["message"] == "Authentication required."


def test_navigation_rejects_invalid_bearer_token():
    gateway, _session, _ui = make_gateway()

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, "not-a-valid-token")
    )

    assert response.status_code == 401


def test_navigation_returns_state_for_authorized_session():
    gateway, session, _ui = make_gateway()

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 200
    assert response.body["data"]["active_view"] == "home"


def test_views_returns_registered_view_names():
    gateway, session, _ui = make_gateway()

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.VIEWS_PATH, session.token)
    )

    assert response.status_code == 200
    assert [view["name"] for view in response.body["data"]["views"]] == [
        "home",
        "settings",
    ]


def test_navigation_write_requires_write_permission():
    gateway, session, _ui = make_gateway(grant_write=False)

    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.NAVIGATION_PATH,
            session.token,
            {"view": "settings"},
        )
    )

    assert response.status_code == 403


def test_navigation_activates_only_registered_view():
    gateway, session, ui = make_gateway()

    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.NAVIGATION_PATH,
            session.token,
            {"view": "settings"},
        )
    )

    assert response.status_code == 200
    assert response.body["data"]["active_view"] == "settings"
    assert ui.navigation_state()["active_view"] == "settings"


def test_navigation_rejects_unknown_view_without_leaking_exception():
    gateway, session, _ui = make_gateway()

    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.NAVIGATION_PATH,
            session.token,
            {"view": "admin"},
        )
    )

    assert response.status_code == 404
    assert response.body["status"] == "error"


def test_navigation_rejects_extra_request_fields():
    gateway, session, _ui = make_gateway()

    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.NAVIGATION_PATH,
            session.token,
            {"view": "settings", "force": True},
        )
    )

    assert response.status_code == 400


def test_read_route_requires_read_permission():
    gateway, session, _ui = make_gateway(grant_read=False)

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 403


def test_revoked_session_is_rejected():
    gateway, session, _ui = make_gateway()
    security = gateway._security
    assert security.revoke_session(session.token)

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 401

def test_gateway_rejects_revoked_session_after_initial_resolution(monkeypatch):
    gateway, session, _ui = make_gateway()
    security = gateway._security
    original_resolve = security.resolve_session
    revoked = False

    def resolve_then_revoke(token):
        nonlocal revoked
        resolved = original_resolve(token)
        if not revoked:
            revoked = True
            assert security.revoke_session(token)
        return resolved

    monkeypatch.setattr(security, "resolve_session", resolve_then_revoke)
    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 401
    assert response.body["message"] == "Authentication required."


def test_gateway_rejects_session_for_unregistered_identity():
    gateway, session, _ui = make_gateway()
    gateway._security.unregister_identity(session.identity.id, "desktop-owner")

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 401


def test_gateway_rejects_malformed_bearer_headers():
    gateway, session, _ui = make_gateway()
    malformed = (
        "Basic " + session.token,
        "Bearer",
        "Bearer ",
        "Bearer  " + session.token,
        "Bearer " + session.token + " ",
        "Bearer " + session.token + "\textra",
    )

    for authorization in malformed:
        response = gateway.handle(
            APIRequest(
                gateway.NAVIGATION_PATH,
                HTTPMethod.GET,
                headers={"Authorization": authorization},
            )
        )
        assert response.status_code == 401


def test_gateway_rejects_unknown_route_after_authentication():
    gateway, session, _ui = make_gateway()

    response = gateway.handle(
        request(HTTPMethod.GET, "/v1/desktop/not-registered", session.token)
    )

    assert response.status_code == 404


def test_gateway_rejects_unsupported_method_after_authentication():
    from sentinel.api.constants import HTTPMethod as Method

    gateway, session, _ui = make_gateway()

    # DELETE is intentionally not registered by the desktop gateway.
    response = gateway.handle(
        request(Method.DELETE, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 405


def test_gateway_uses_atomic_session_authorization(monkeypatch):
    gateway, session, _ui = make_gateway()
    security = gateway._security
    calls = {"authorize": 0}

    original_authorize = security.authorize_session

    def authorize_once(candidate, permission):
        calls["authorize"] += 1
        return original_authorize(candidate, permission)

    def reject_split_active_check(_candidate):
        raise AssertionError("gateway must not split active and permission checks")

    monkeypatch.setattr(security, "authorize_session", authorize_once)
    monkeypatch.setattr(security, "is_active_session", reject_split_active_check)

    response = gateway.handle(
        request(HTTPMethod.GET, gateway.NAVIGATION_PATH, session.token)
    )

    assert response.status_code == 200
    assert calls["authorize"] == 1


def test_voice_transcription_uses_authenticated_bounded_session():
    import base64

    from sentinel.voice import SpeechResult, VoiceRouter, VoiceSession
    from sentinel.voice.interfaces import SpeechRecognizer

    class Recognizer(SpeechRecognizer):
        def transcribe(
            self, audio: bytes, *, language: str | None = None
        ) -> SpeechResult:
            assert audio == b"audio"
            return SpeechResult("recognized text", language, 0.9)

    gateway, session, _ui = make_gateway()
    gateway = DesktopAPIGateway(
        gateway._security,
        gateway._ui,
        VoiceSession(VoiceRouter(recognizers={"en": Recognizer()})),
    )
    payload = {
        "language": "en",
        "audio_base64": base64.b64encode(b"audio").decode("ascii"),
    }

    denied = gateway.handle(
        request(HTTPMethod.POST, gateway.VOICE_TRANSCRIBE_PATH, body=payload)
    )
    assert denied.status_code == 401

    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.VOICE_TRANSCRIBE_PATH,
            session.token,
            payload,
        )
    )
    assert response.status_code == 200
    assert response.body["data"]["text"] == "recognized text"
    assert response.body["data"]["language"] == "en"
    assert response.body["data"]["confidence"] == 0.9


def test_voice_transcription_rejects_invalid_and_oversized_base64():
    from sentinel.voice import VoiceRouter, VoiceSession
    from sentinel.voice.interfaces import SpeechRecognizer, SpeechResult

    class Recognizer(SpeechRecognizer):
        def transcribe(
            self, audio: bytes, *, language: str | None = None
        ) -> SpeechResult:
            return SpeechResult("ok", language)

    gateway, session, _ui = make_gateway()
    gateway = DesktopAPIGateway(
        gateway._security,
        gateway._ui,
        VoiceSession(
            VoiceRouter(recognizers={"en": Recognizer()}),
            max_audio_bytes=3,
        ),
    )
    for encoded in ("not base64!", "YWJjZA=="):
        response = gateway.handle(
            request(
                HTTPMethod.POST,
                gateway.VOICE_TRANSCRIBE_PATH,
                session.token,
                {"language": "en", "audio_base64": encoded},
            )
        )
        assert response.status_code == 400


def test_voice_synthesis_uses_authenticated_bounded_session():
    from sentinel.voice import VoiceRouter, VoiceSession
    from sentinel.voice.interfaces import SpeechSynthesizer

    class Synthesizer(SpeechSynthesizer):
        def synthesize(
            self, text: str, *, language: str | None = None
        ) -> bytes:
            assert text == "hello"
            return b"audio-output"

    gateway, session, _ui = make_gateway()
    gateway = DesktopAPIGateway(
        gateway._security,
        gateway._ui,
        VoiceSession(VoiceRouter(synthesizers={"en": Synthesizer()})),
    )
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.VOICE_SYNTHESIZE_PATH,
            session.token,
            {"language": "en", "text": "hello"},
        )
    )
    assert response.status_code == 200
    assert response.body["data"]["audio_base64"] == "YXVkaW8tb3V0cHV0"
    assert response.body["data"]["encoding"] == "base64"


def test_voice_routes_are_not_registered_without_voice_session():
    gateway, session, _ui = make_gateway()
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.VOICE_TRANSCRIBE_PATH,
            session.token,
            {"language": "en", "audio_base64": "YQ=="},
        )
    )
    assert response.status_code == 404


def test_memory_routes_are_session_scoped_and_authenticated():
    from sentinel.memory.service import MemoryService

    gateway, session, _ui = make_gateway()
    memory = MemoryService()
    gateway = DesktopAPIGateway(
        gateway._security,
        gateway._ui,
        memory_service=memory,
    )
    payload = {
        "id": "desktop-note-1",
        "content": {"note": "private owner note"},
        "importance": 2,
        "memory_type": "long_term",
    }

    denied = gateway.handle(
        request(HTTPMethod.POST, gateway.MEMORY_PATH, body=payload)
    )
    assert denied.status_code == 401

    created = gateway.handle(
        request(HTTPMethod.POST, gateway.MEMORY_PATH, session.token, payload)
    )
    assert created.status_code == 201
    assert created.body["data"]["id"] == "desktop-note-1"
    assert created.body["data"]["content"] == {"note": "private owner note"}

    listed = gateway.handle(
        request(HTTPMethod.GET, gateway.MEMORY_PATH, session.token)
    )
    assert listed.status_code == 200
    assert [item["id"] for item in listed.body["data"]["memories"]] == [
        "desktop-note-1"
    ]

    assert gateway._security.revoke_session(session.token)
    revoked = gateway.handle(
        request(HTTPMethod.GET, gateway.MEMORY_PATH, session.token)
    )
    assert revoked.status_code == 401


def test_memory_routes_are_not_registered_without_service():
    gateway, session, _ui = make_gateway()
    response = gateway.handle(
        request(HTTPMethod.GET, gateway.MEMORY_PATH, session.token)
    )
    assert response.status_code == 404


def test_memory_create_rejects_boolean_importance_and_extra_fields():
    from sentinel.memory.service import MemoryService

    gateway, session, _ui = make_gateway()
    gateway = DesktopAPIGateway(
        gateway._security,
        gateway._ui,
        memory_service=MemoryService(),
    )
    for payload in (
        {
            "id": "bad-bool",
            "content": "note",
            "importance": True,
            "memory_type": "long_term",
        },
        {
            "id": "bad-extra",
            "content": "note",
            "importance": 1,
            "memory_type": "long_term",
            "owner_id": "another-user",
        },
    ):
        response = gateway.handle(
            request(HTTPMethod.POST, gateway.MEMORY_PATH, session.token, payload)
        )
        assert response.status_code == 400


def test_memory_search_get_upsert_delete_are_owner_scoped():
    from sentinel.memory.service import MemoryService

    gateway, session, _ui = make_gateway()
    gateway = DesktopAPIGateway(
        gateway._security, gateway._ui, memory_service=MemoryService()
    )
    original = {
        "id": "owner-note",
        "content": {"text": "first version"},
        "importance": 1,
        "memory_type": "long_term",
    }
    created = gateway.handle(
        request(HTTPMethod.POST, gateway.MEMORY_PATH, session.token, original)
    )
    assert created.status_code == 201

    searched = gateway.handle(
        request(
            HTTPMethod.POST, gateway.MEMORY_SEARCH_PATH, session.token,
            {"keyword": "first version"},
        )
    )
    assert searched.status_code == 200
    assert [item["id"] for item in searched.body["data"]["memories"]] == [
        "owner-note"
    ]

    fetched = gateway.handle(
        request(
            HTTPMethod.POST, gateway.MEMORY_GET_PATH, session.token,
            {"id": "owner-note"},
        )
    )
    assert fetched.status_code == 200
    assert fetched.body["data"]["content"] == {"text": "first version"}

    updated = gateway.handle(
        request(
            HTTPMethod.POST, gateway.MEMORY_UPSERT_PATH, session.token,
            {
                "id": "owner-note",
                "content": {"text": "updated version"},
                "importance": 3,
                "memory_type": "long_term",
            },
        )
    )
    assert updated.status_code == 200
    assert updated.body["data"]["content"] == {"text": "updated version"}

    deleted = gateway.handle(
        request(
            HTTPMethod.POST, gateway.MEMORY_DELETE_PATH, session.token,
            {"id": "owner-note"},
        )
    )
    assert deleted.status_code == 200
    assert deleted.body["status"] == "success"
    assert deleted.body["data"]["id"] == "owner-note"


def test_memory_search_rejects_empty_and_extra_fields():
    from sentinel.memory.service import MemoryService

    gateway, session, _ui = make_gateway()
    gateway = DesktopAPIGateway(
        gateway._security, gateway._ui, memory_service=MemoryService()
    )
    for payload in ({"keyword": " "}, {"keyword": "x", "owner_id": "other"}):
        response = gateway.handle(
            request(
                HTTPMethod.POST, gateway.MEMORY_SEARCH_PATH, session.token, payload
            )
        )
        assert response.status_code == 400


def test_agent_run_requires_authentication_and_uses_session_identity(monkeypatch):
    from types import SimpleNamespace

    from sentinel.agent.coordinator import AgentCoordinator

    gateway, session, _ui = make_gateway(grant_execute=True)
    coordinator = object.__new__(AgentCoordinator)
    calls = []

    def run(goal, *, limits, identity):
        calls.append((goal, limits, identity))
        return SimpleNamespace(
            goal=goal,
            state=SimpleNamespace(value="completed"),
            budget=SimpleNamespace(iterations_used=1, actions_used=1),
            observations=(),
            error=None,
        )

    monkeypatch.setattr(coordinator, "run", run)
    gateway = DesktopAPIGateway(
        gateway._security, gateway._ui, agent_coordinator=coordinator
    )
    payload = {
        "goal_id": "desktop-goal",
        "description": "Summarize my notes",
        "max_iterations": 2,
        "max_actions": 4,
    }

    denied = gateway.handle(
        request(HTTPMethod.POST, gateway.AGENT_RUN_PATH, body=payload)
    )
    assert denied.status_code == 401

    response = gateway.handle(
        request(HTTPMethod.POST, gateway.AGENT_RUN_PATH, session.token, payload)
    )
    assert response.status_code == 200
    assert response.body["data"]["state"] == "completed"
    assert len(calls) == 1
    assert calls[0][2] is session.identity
    assert calls[0][1].max_actions == 4


def test_agent_run_requires_execute_permission(monkeypatch):
    from sentinel.agent.coordinator import AgentCoordinator

    gateway, session, _ui = make_gateway()
    coordinator = object.__new__(AgentCoordinator)
    calls = []

    def run(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("agent must not run without execute permission")

    monkeypatch.setattr(coordinator, "run", run)
    gateway = DesktopAPIGateway(
        gateway._security, gateway._ui, agent_coordinator=coordinator
    )
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.AGENT_RUN_PATH,
            session.token,
            {"goal_id": "desktop-goal", "description": "Summarize my notes"},
        )
    )

    assert response.status_code == 403
    assert calls == []


def test_agent_run_rejects_unbounded_or_extra_request_fields(monkeypatch):
    from sentinel.agent.coordinator import AgentCoordinator

    gateway, session, _ui = make_gateway(grant_execute=True)
    coordinator = object.__new__(AgentCoordinator)
    monkeypatch.setattr(coordinator, "run", lambda *_args, **_kwargs: None)
    gateway = DesktopAPIGateway(
        gateway._security, gateway._ui, agent_coordinator=coordinator
    )
    payloads = (
        {"goal_id": "g", "description": "x", "max_actions": 1000},
        {"goal_id": "g", "description": "x", "owner_id": "other"},
        {"goal_id": "g", "description": "x", "max_iterations": True},
    )
    for payload in payloads:
        response = gateway.handle(
            request(HTTPMethod.POST, gateway.AGENT_RUN_PATH, session.token, payload)
        )
        assert response.status_code == 400


def test_agent_route_is_not_registered_without_coordinator():
    gateway, session, _ui = make_gateway()
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.AGENT_RUN_PATH,
            session.token,
            {"goal_id": "g", "description": "x"},
        )
    )
    assert response.status_code == 404


def test_desktop_session_can_be_provisioned_through_local_gateway():
    gateway, _session, _ui = make_gateway()
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.SESSION_PATH,
            body={"username": "desktop-owner", "password": "test-only-secret"},
        )
    )
    assert response.status_code == 201
    token = response.body["data"]["session_token"]
    assert isinstance(token, str) and token
    assert gateway._security.resolve_session(token) is not None


def test_desktop_session_rejects_invalid_credentials_without_issuing_token():
    gateway, _session, _ui = make_gateway()
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.SESSION_PATH,
            body={"username": "desktop-owner", "password": "wrong-secret"},
        )
    )
    assert response.status_code == 401
    assert "session_token" not in response.body.get("data", {})


def test_desktop_session_rejects_extra_fields():
    gateway, _session, _ui = make_gateway()
    response = gateway.handle(
        request(
            HTTPMethod.POST,
            gateway.SESSION_PATH,
            body={
                "username": "desktop-owner",
                "password": "test-only-secret",
                "role": "admin",
            },
        )
    )
    assert response.status_code == 400


def test_desktop_session_can_be_revoked_by_its_bearer_token():
    gateway, session, _ui = make_gateway()
    response = gateway.handle(
        request(HTTPMethod.POST, gateway.SESSION_REVOKE_PATH, session.token)
    )
    assert response.status_code == 200
    assert response.body["data"]["revoked"] is True
    assert gateway._security.resolve_session(session.token) is None

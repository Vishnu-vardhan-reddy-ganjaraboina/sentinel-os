from sentinel.api.constants import HTTPMethod
from sentinel.api.request import APIRequest
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.ui.service import UIService
from sentinel.ui.view import UIView

from sentinel.desktop.gateway import DesktopAPIGateway


def make_gateway(*, grant_read: bool = True, grant_write: bool = True):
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
        "Bearer " + session.token + "\\textra",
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

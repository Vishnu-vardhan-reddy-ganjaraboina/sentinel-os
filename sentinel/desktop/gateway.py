"""Authenticated in-process API boundary for the desktop host.

This adapter deliberately does not open a network listener. A trusted desktop
host can call it after it has established a protected local IPC channel. The
host must never expose this object directly to an unauthenticated network.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from sentinel.agent.contracts import AgentGoal, AgentLimits
from sentinel.agent.coordinator import AgentCoordinator
from sentinel.api.constants import HTTPMethod, HTTPStatus, ResponseStatus
from sentinel.api.interfaces import Request, Response
from sentinel.api.manager import APIManager
from sentinel.api.response import APIResponse
from sentinel.memory.constants import MemoryType
from sentinel.memory.service import MemoryService
from sentinel.security.constants import Permission
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.manager import SecurityManager
from sentinel.security.session import SecuritySession
from sentinel.ui.exceptions import ViewNotFoundError
from sentinel.ui.service import UIService
from sentinel.voice.session import VoiceSession


class DesktopAPIGateway:
    """Expose a small, authenticated desktop API over the API dispatcher."""

    NAVIGATION_PATH = "/v1/desktop/navigation"
    VIEWS_PATH = "/v1/desktop/views"
    VOICE_TRANSCRIBE_PATH = "/v1/desktop/voice/transcribe"
    VOICE_SYNTHESIZE_PATH = "/v1/desktop/voice/synthesize"
    MEMORY_PATH = "/v1/desktop/memory"
    MEMORY_SEARCH_PATH = "/v1/desktop/memory/search"
    MEMORY_GET_PATH = "/v1/desktop/memory/get"
    MEMORY_UPSERT_PATH = "/v1/desktop/memory/upsert"
    MEMORY_DELETE_PATH = "/v1/desktop/memory/delete"
    AGENT_RUN_PATH = "/v1/desktop/agent/run"
    SESSION_PATH = "/v1/desktop/session"
    SESSION_REVOKE_PATH = "/v1/desktop/session/revoke"

    def __init__(
        self,
        security: SecurityManager,
        ui: UIService,
        voice_session: VoiceSession | None = None,
        memory_service: MemoryService | None = None,
        agent_coordinator: AgentCoordinator | None = None,
    ) -> None:
        if not isinstance(security, SecurityManager):
            raise TypeError("security must be a SecurityManager")
        if not isinstance(ui, UIService):
            raise TypeError("ui must be a UIService")

        if voice_session is not None and not isinstance(voice_session, VoiceSession):
            raise TypeError("voice_session must be a VoiceSession or None")
        if memory_service is not None and not isinstance(memory_service, MemoryService):
            raise TypeError("memory_service must be a MemoryService or None")
        if agent_coordinator is not None and not isinstance(
            agent_coordinator, AgentCoordinator
        ):
            raise TypeError(
                "agent_coordinator must be an AgentCoordinator or None"
            )

        self._security = security
        self._ui = ui
        self._voice_session = voice_session
        self._memory_service = memory_service
        self._agent_coordinator = agent_coordinator
        if self._memory_service is not None:
            self._memory_service.bind_security_manager(security)
        self._api = APIManager()
        self._api.add_route(
            HTTPMethod.POST, self.SESSION_REVOKE_PATH, self._revoke_session
        )
        self._api.add_route(HTTPMethod.GET, self.NAVIGATION_PATH, self._get_navigation)
        self._api.add_route(HTTPMethod.GET, self.VIEWS_PATH, self._get_views)
        self._api.add_route(HTTPMethod.POST, self.NAVIGATION_PATH, self._activate_view)
        if self._memory_service is not None:
            self._api.add_route(HTTPMethod.GET, self.MEMORY_PATH, self._list_memory)
            self._api.add_route(HTTPMethod.POST, self.MEMORY_PATH, self._create_memory)
            self._api.add_route(
                HTTPMethod.POST, self.MEMORY_SEARCH_PATH, self._search_memory
            )
            self._api.add_route(HTTPMethod.POST, self.MEMORY_GET_PATH, self._get_memory)
            self._api.add_route(
                HTTPMethod.POST, self.MEMORY_UPSERT_PATH, self._upsert_memory
            )
            self._api.add_route(
                HTTPMethod.POST, self.MEMORY_DELETE_PATH, self._delete_memory
            )
        if self._agent_coordinator is not None:
            self._api.add_route(HTTPMethod.POST, self.AGENT_RUN_PATH, self._run_agent)
        if self._voice_session is not None:
            self._api.add_route(
                HTTPMethod.POST, self.VOICE_TRANSCRIBE_PATH, self._transcribe_voice
            )
            self._api.add_route(
                HTTPMethod.POST, self.VOICE_SYNTHESIZE_PATH, self._synthesize_voice
            )

    def handle(self, request: Request) -> Response:
        """Authenticate and authorize a request before dispatching its handler."""
        if not isinstance(request, Request):
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid API request.")

        # Session creation is the only unauthenticated route. The local IPC
        # transport authenticates the OS peer before the request reaches here;
        # this handler additionally verifies account credentials.
        if request.path == self.SESSION_PATH:
            if request.method is not HTTPMethod.POST:
                return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed.")
            return self._create_session(request)

        session = self._session_for(request)
        if session is None:
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")

        if request.path == self.AGENT_RUN_PATH and self._agent_coordinator is None:
            return self._error(HTTPStatus.NOT_FOUND, "Agent service is unavailable.")

        permission = (
            Permission.READ
            if request.method is HTTPMethod.GET
            else Permission.EXECUTE
            if (
                request.method is HTTPMethod.POST
                and request.path == self.AGENT_RUN_PATH
            )
            else Permission.WRITE
            if request.method is HTTPMethod.POST
            else None
        )
        if permission is None:
            return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed.")

        # authorize_session checks session identity, token digest, expiry,
        # registration, and permission together under SecurityManager's lock.
        # Do not split this into is_active_session() plus authorize_session():
        # that creates an avoidable revocation window between the two checks.
        if not self._security.authorize_session(session, permission):
            if not self._security.is_active_session(session):
                return self._error(
                    HTTPStatus.UNAUTHORIZED,
                    "Authentication required.",
                )
            return self._error(HTTPStatus.FORBIDDEN, "Permission denied.")

        # Application handlers execute after the security lock is released.
        return self._api.handle(request)

    def _session_for(self, request: Request) -> SecuritySession | None:
        authorization = request.headers.get("Authorization", "")
        scheme, separator, token = authorization.partition(" ")
        if (
            not separator
            or scheme.casefold() != "bearer"
            or not token
            or token != token.strip()
            or " " in token
            or "\t" in token
        ):
            return None
        return self._security.resolve_session(token)

    def _create_session(self, request: Request) -> APIResponse:
        body: Any = request.body
        if (
            not isinstance(body, dict)
            or set(body) != {"username", "password"}
            or not isinstance(body["username"], str)
            or not isinstance(body["password"], str)
            or not body["username"].strip()
            or len(body["username"]) > 128
            or not body["password"]
            or len(body["password"]) > 1024
        ):
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Request body must contain a valid username and password.",
            )
        try:
            session = self._security.create_session(
                SecurityCredentials(body["username"], body["password"]),
                ttl_seconds=3600,
            )
        except (TypeError, ValueError):
            return self._error(
                HTTPStatus.UNAUTHORIZED, "Credentials were not accepted."
            )
        if session is None:
            return self._error(
                HTTPStatus.UNAUTHORIZED, "Credentials were not accepted."
            )
        return APIResponse(
            status_code=HTTPStatus.CREATED,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {
                    "session_token": session.token,
                    "session_id": session.session_id,
                    "expires_at": session.expires_at.isoformat(),
                },
            },
        )

    def _revoke_session(self, request: Request) -> APIResponse:
        session = self._session_for(request)
        if session is None:
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")
        if not self._security.revoke_session(session.token):
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {"revoked": True},
            },
        )

    def _get_navigation(self, _request: Request) -> APIResponse:
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": self._ui.navigation_state(),
            },
        )

    def _get_views(self, _request: Request) -> APIResponse:
        views = [
            {
                "name": view.name,
                "state": view.state.value,
            }
            for view in self._ui.views()
        ]
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {"views": views},
            },
        )

    def _activate_view(self, request: Request) -> APIResponse:
        body: Any = request.body
        if not isinstance(body, dict) or set(body) != {"view"}:
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Request body must contain only a view name.",
            )
        name = body["view"]
        if not isinstance(name, str) or not name.strip():
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid view name.")
        try:
            view = self._ui.activate_view(name)
        except ViewNotFoundError:
            return self._error(HTTPStatus.NOT_FOUND, "View not found.")
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {
                    "active_view": view.name,
                    "navigation": self._ui.navigation_state(),
                },
            },
        )

    @staticmethod
    def _memory_entry_data(entry: Any) -> dict[str, Any]:
        return {
            "id": entry.id,
            "content": entry.content,
            "importance": entry.importance,
            "memory_type": entry.memory_type.value,
            "created_at": entry.created_at.isoformat(),
            "owner_type": entry.owner_type.value,
        }

    def _list_memory(self, request: Request) -> APIResponse:
        if self._memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        session = self._session_for(request)
        if session is None:
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")
        try:
            entries = self._memory_service.list_for_session(session)
        except PermissionError:
            return self._error(HTTPStatus.UNAUTHORIZED, "Memory session is invalid.")
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {
                    "memories": [
                        self._memory_entry_data(entry) for entry in entries
                    ]
                },
            },
        )

    def _create_memory(self, request: Request) -> APIResponse:
        if self._memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        session = self._session_for(request)
        if session is None:
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")
        body: Any = request.body
        required = {"id", "content", "importance", "memory_type"}
        if not isinstance(body, dict) or set(body) != required:
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Request body must contain id, content, importance and memory_type.",
            )
        if (
            not isinstance(body["id"], str)
            or not body["id"].strip()
            or isinstance(body["importance"], bool)
            or not isinstance(body["importance"], int)
            or body["importance"] < 0
            or not isinstance(body["memory_type"], str)
        ):
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid memory fields.")
        try:
            memory_type = MemoryType(body["memory_type"])
            entry = self._memory_service.create_for_session(
                session,
                body["id"],
                body["content"],
                importance=body["importance"],
                memory_type=memory_type,
            )
        except (ValueError, TypeError):
            return self._error(HTTPStatus.BAD_REQUEST, "Memory input was rejected.")
        except PermissionError:
            return self._error(HTTPStatus.UNAUTHORIZED, "Memory session is invalid.")
        return APIResponse(
            status_code=HTTPStatus.CREATED,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": self._memory_entry_data(entry),
            },
        )

    def _run_agent(self, request: Request) -> APIResponse:
        if self._agent_coordinator is None:
            return self._error(HTTPStatus.NOT_FOUND, "Agent service is unavailable.")
        session = self._session_for(request)
        if session is None:
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")
        body: Any = request.body
        if not isinstance(body, dict) or set(body) - {
            "goal_id", "description", "max_iterations", "max_actions"
        } or not {"goal_id", "description"}.issubset(body):
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid agent request fields.")
        goal_id = body["goal_id"]
        description = body["description"]
        if (
            not isinstance(goal_id, str) or not goal_id.strip() or len(goal_id) > 128
            or not isinstance(description, str)
            or not description.strip() or len(description) > 8_000
        ):
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid agent goal.")
        iterations = body.get("max_iterations", 3)
        actions = body.get("max_actions", 5)
        if (
            isinstance(iterations, bool) or not isinstance(iterations, int)
            or not 1 <= iterations <= 10
            or isinstance(actions, bool) or not isinstance(actions, int)
            or not 1 <= actions <= 20
        ):
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Agent limits are outside the allowed range.",
            )
        try:
            result = self._agent_coordinator.run(
                AgentGoal(goal_id=goal_id, description=description),
                limits=AgentLimits(
                    max_iterations=iterations,
                    max_actions=actions,
                    max_replans=min(2, iterations - 1),
                    max_retries_per_step=0,
                    max_parallel_steps=1,
                    max_duration_seconds=60,
                ),
                identity=session.identity,
            )
        except (TypeError, ValueError, PermissionError):
            return self._error(HTTPStatus.BAD_REQUEST, "Agent request was rejected.")
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {
                    "goal_id": result.goal.goal_id,
                    "state": result.state.value,
                    "iterations_used": result.budget.iterations_used,
                    "actions_used": result.budget.actions_used,
                    "observations": [
                        {
                            "observation_id": item.observation_id,
                            "summary": item.summary,
                            "completed_step_ids": list(item.completed_step_ids),
                            "failed_step_ids": list(item.failed_step_ids),
                        }
                        for item in result.observations
                    ],
                    "error": result.error,
                },
            },
        )

    def _memory_request_session(
        self, request: Request
    ) -> SecuritySession | APIResponse:
        if self._memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        session = self._session_for(request)
        if session is None:
            return self._error(HTTPStatus.UNAUTHORIZED, "Authentication required.")
        return session

    def _search_memory(self, request: Request) -> APIResponse:
        session = self._memory_request_session(request)
        if isinstance(session, APIResponse):
            return session
        memory_service = self._memory_service
        if memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        body: Any = request.body
        if not isinstance(body, dict) or set(body) != {"keyword"}:
            return self._error(
                HTTPStatus.BAD_REQUEST, "Request body must contain keyword."
            )
        keyword = body["keyword"]
        if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 512:
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid memory search keyword.")
        try:
            entries = memory_service.search_for_session(session, keyword)
        except PermissionError:
            return self._error(HTTPStatus.UNAUTHORIZED, "Memory session is invalid.")
        return APIResponse(status_code=HTTPStatus.OK, body={
            "status": ResponseStatus.SUCCESS.value,
            "data": {"memories": [self._memory_entry_data(item) for item in entries]},
        })

    def _get_memory(self, request: Request) -> APIResponse:
        session = self._memory_request_session(request)
        if isinstance(session, APIResponse):
            return session
        memory_service = self._memory_service
        if memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        body: Any = request.body
        if not isinstance(body, dict) or set(body) != {"id"}:
            return self._error(HTTPStatus.BAD_REQUEST, "Request body must contain id.")
        memory_id = body["id"]
        if not isinstance(memory_id, str) or not memory_id.strip():
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid memory ID.")
        try:
            entry = memory_service.get_for_session(session, memory_id)
        except (KeyError, LookupError):
            return self._error(HTTPStatus.NOT_FOUND, "Memory not found.")
        except PermissionError:
            return self._error(HTTPStatus.UNAUTHORIZED, "Memory session is invalid.")
        return APIResponse(status_code=HTTPStatus.OK, body={
            "status": ResponseStatus.SUCCESS.value,
            "data": self._memory_entry_data(entry),
        })

    def _upsert_memory(self, request: Request) -> APIResponse:
        session = self._memory_request_session(request)
        if isinstance(session, APIResponse):
            return session
        memory_service = self._memory_service
        if memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        body: Any = request.body
        required = {"id", "content", "importance", "memory_type"}
        if not isinstance(body, dict) or set(body) != required:
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid memory update fields.")
        if (
            not isinstance(body["id"], str) or not body["id"].strip()
            or isinstance(body["importance"], bool)
            or not isinstance(body["importance"], int) or body["importance"] < 0
            or not isinstance(body["memory_type"], str)
        ):
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid memory update fields.")
        try:
            entry = memory_service.upsert_for_session(
                session, body["id"], body["content"],
                importance=body["importance"],
                memory_type=MemoryType(body["memory_type"]),
            )
        except (ValueError, TypeError):
            return self._error(HTTPStatus.BAD_REQUEST, "Memory update was rejected.")
        except PermissionError:
            return self._error(HTTPStatus.UNAUTHORIZED, "Memory session is invalid.")
        return APIResponse(status_code=HTTPStatus.OK, body={
            "status": ResponseStatus.SUCCESS.value,
            "data": self._memory_entry_data(entry),
        })

    def _delete_memory(self, request: Request) -> APIResponse:
        session = self._memory_request_session(request)
        if isinstance(session, APIResponse):
            return session
        memory_service = self._memory_service
        if memory_service is None:
            return self._error(HTTPStatus.NOT_FOUND, "Memory service is unavailable.")
        body: Any = request.body
        if not isinstance(body, dict) or set(body) != {"id"}:
            return self._error(HTTPStatus.BAD_REQUEST, "Request body must contain id.")
        memory_id = body["id"]
        if not isinstance(memory_id, str) or not memory_id.strip():
            return self._error(HTTPStatus.BAD_REQUEST, "Invalid memory ID.")
        try:
            entry = memory_service.delete_for_session(session, memory_id)
        except (KeyError, LookupError):
            return self._error(HTTPStatus.NOT_FOUND, "Memory not found.")
        except PermissionError:
            return self._error(HTTPStatus.UNAUTHORIZED, "Memory session is invalid.")
        return APIResponse(status_code=HTTPStatus.OK, body={
            "status": ResponseStatus.SUCCESS.value,
            "data": self._memory_entry_data(entry),
        })

    def _voice_body(self, request: Request) -> tuple[str, bytes] | APIResponse:
        voice_session = self._voice_session
        if voice_session is None:
            return self._error(HTTPStatus.NOT_FOUND, "Voice service is unavailable.")
        body: Any = request.body
        if (
            not isinstance(body, dict)
            or set(body) != {"language", "audio_base64"}
            or not isinstance(body.get("language"), str)
            or not isinstance(body.get("audio_base64"), str)
        ):
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Request body must contain language and audio_base64.",
            )
        encoded = body["audio_base64"]
        max_encoded = ((voice_session.max_audio_bytes + 2) // 3) * 4
        if not encoded or len(encoded) > max_encoded:
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Audio exceeds the configured limit.",
            )
        try:
            audio = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "Audio encoding is invalid.")
        if not audio or len(audio) > voice_session.max_audio_bytes:
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Audio exceeds the configured limit.",
            )
        return body["language"], audio

    def _transcribe_voice(self, request: Request) -> APIResponse:
        if self._voice_session is None:
            return self._error(HTTPStatus.NOT_FOUND, "Voice service is unavailable.")
        parsed = self._voice_body(request)
        if isinstance(parsed, APIResponse):
            return parsed
        language, audio = parsed
        try:
            result = self._voice_session.transcribe(audio, language=language)
        except LookupError:
            return self._error(HTTPStatus.BAD_REQUEST, "Voice language is unavailable.")
        except (TypeError, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "Voice input was rejected.")
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {
                    "text": result.text,
                    "language": result.language,
                    "confidence": result.confidence,
                },
            },
        )

    def _synthesize_voice(self, request: Request) -> APIResponse:
        if self._voice_session is None:
            return self._error(HTTPStatus.NOT_FOUND, "Voice service is unavailable.")
        body: Any = request.body
        if (
            not isinstance(body, dict)
            or set(body) != {"language", "text"}
            or not isinstance(body.get("language"), str)
            or not isinstance(body.get("text"), str)
        ):
            return self._error(
                HTTPStatus.BAD_REQUEST,
                "Request body must contain language and text.",
            )
        try:
            audio = self._voice_session.synthesize(
                body["text"],
                language=body["language"],
            )
        except LookupError:
            return self._error(HTTPStatus.BAD_REQUEST, "Voice language is unavailable.")
        except (TypeError, ValueError):
            return self._error(HTTPStatus.BAD_REQUEST, "Voice output was rejected.")
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={
                "status": ResponseStatus.SUCCESS.value,
                "data": {
                    "audio_base64": base64.b64encode(audio).decode("ascii"),
                    "encoding": "base64",
                },
            },
        )

    @staticmethod
    def _error(status: HTTPStatus, message: str) -> APIResponse:
        return APIResponse(
            status_code=status,
            body={
                "status": ResponseStatus.ERROR.value,
                "message": message,
            },
        )

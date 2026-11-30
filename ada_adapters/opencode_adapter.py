"""OpenCode 2.4.2 HTTP/SSE client for locally authorized Git roots."""

from contextlib import contextmanager
import json
import os
import re
from threading import Event, Lock, Thread

import httpx

from ada_core import (
    AgentEvent, CapabilityError, CapabilityKind, ErrorCode, ExtensionManifest,
    ExtensionState, HealthReport, PermissionSet, ProjectRegistryPort, SideEffectProfile,
)
from .projects_sqlite import SqliteProjectAllowlistStore, project_root

_HOSTS = ("127.0.0.1", "localhost")
_DEFAULT_URL = "http://127.0.0.1:4096"
_TOOL_EVENTS = {"session.tool.called", "session.tool.success", "session.tool.failed"}
_TERMINAL_EVENTS = {"session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"}
_PERMISSION_EVENTS = {"permission.asked", "permission.replied"}
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_TRANSPORT_ERRORS = (httpx.HTTPError, httpx.StreamError, OSError)
_TASK_ERRORS = (*_TRANSPORT_ERRORS, ValueError, KeyError, TypeError)


def _settings(base_url):
    try:
        url = httpx.URL(os.getenv("OPENCODE_SERVER_URL", _DEFAULT_URL) if base_url is None else base_url)
    except httpx.InvalidURL:
        raise ValueError("OpenCode requires a loopback HTTP origin.") from None
    if (url.scheme not in ("http", "https") or url.host not in _HOSTS or url.userinfo
            or url.path != "/" or url.query or url.fragment):
        raise ValueError("OpenCode requires a loopback HTTP origin.")
    password = os.getenv("OPENCODE_SERVER_PASSWORD", "")
    if not password.strip():
        raise ValueError("OPENCODE_SERVER_PASSWORD is required.")
    return url.copy_with(host="127.0.0.1"), httpx.BasicAuth("opencode", password)


def _sse(response):
    data = []
    for line in response.iter_lines():
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            yield json.loads("\n".join(data))
            data.clear()


def _close_on_cancel(response, cancel, finished, interrupt):
    while not finished.wait(0.05):
        if cancel.is_set():
            # Closing a synchronous response may not wake an in-flight read.
            interrupt()
            try:
                response.close()
            except (httpx.HTTPError, OSError):
                pass  # The reader still unwinds on its bounded read timeout.
            return


def _opaque_id(value, prefix):
    return isinstance(value, str) and re.fullmatch(rf"{prefix}[A-Za-z0-9_-]+", value)


class OpenCodeAgentAdapter:
    manifest = ExtensionManifest(
        "agent.opencode", CapabilityKind.AGENT, SideEffectProfile.NON_IDEMPOTENT_MUTATION,
        permissions=PermissionSet(network_hosts=_HOSTS),
    )

    def __init__(self, *, base_url=None, client=None, project_registry: ProjectRegistryPort | None = None):
        self._url, self._auth = _settings(base_url)
        self._client, self._owns_client = client, client is None
        self._projects = project_registry
        self._lock = Lock()
        self._active: dict[str, tuple[Event, dict[str, bool | None]]] = {}

    @staticmethod
    def probe() -> HealthReport:
        try:
            _settings(None)
        except ValueError as error:
            return HealthReport(ExtensionState.UNAVAILABLE_DEPENDENCY, reason=str(error))
        return HealthReport(ExtensionState.READY)

    def shutdown(self):
        with self._lock:
            if self._owns_client and self._client is not None:
                self._client.close()
                self._client = None

    def _http(self, method, path, *, stream=False, **kwargs):
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(trust_env=False)
            client = self._client
        send = client.stream if stream else client.request
        response = send(method, self._url.join(path), auth=self._auth, follow_redirects=False,
                        timeout=httpx.Timeout(5, read=25 if stream else 5), **kwargs)
        return response if stream else response.raise_for_status()

    def _error(self, message, code=ErrorCode.EXECUTION_FAILED, *, uncertain=False):
        return CapabilityError(code, self.manifest.capability, message, extension_id=self.manifest.extension_id,
                               side_effect_uncertain=uncertain)

    @contextmanager
    def _events(self, cancel, interrupt):
        with self._http("GET", "/api/event", stream=True, headers={"Accept": "text/event-stream"}) as response:
            response.raise_for_status()
            done = Event()
            watcher = Thread(target=_close_on_cancel, args=(response, cancel, done, interrupt), daemon=True)
            watcher.start()
            try:
                frames = _sse(response)
                if not any(frame["type"] == "server.connected" for frame in frames):
                    raise ValueError("OpenCode event stream did not connect.")
                yield frames
            finally:
                done.set()
                watcher.join()

    def _authorize(self, project, request):
        try:
            directory = project_root(request.project_path)
        except ValueError:
            directory = None
        if (not project or project.project_id != request.project_id or project.alias != request.project_alias
                or directory is None or str(directory) != project.canonical_path):
            raise self._error("Project is not authorized.", ErrorCode.PERMISSION_DENIED)
        return directory

    def _session(self, directory, session_id):
        if session_id:
            if not _opaque_id(session_id, "ses"):
                raise self._error("Invalid OpenCode session ID.", ErrorCode.PERMISSION_DENIED)
            response = self._http("GET", f"/api/session/{session_id}")
        else:
            response = self._http("POST", "/api/session", json={"location": {"directory": str(directory)}})
        session = response.json()["data"]
        sid = session["id"]
        raw_dir = session["location"]["directory"]
        try:
            session_dir = project_root(raw_dir) if isinstance(raw_dir, str) else None
        except ValueError:
            session_dir = None
        if (not _opaque_id(sid, "ses") or (session_id and sid != session_id)
                or session_dir is None or str(session_dir) != str(directory)):
            raise self._error("OpenCode session does not belong to the authorized project.", ErrorCode.PERMISSION_DENIED)
        times = session.get("time", {})
        if times.get("busy", 0) > times.get("idle", 0):
            raise self._error("OpenCode session is already running.")
        return sid

    def run_task(self, request, *, on_event, cancel_event):
        if cancel_event.is_set():
            return
        projects = self._projects if self._projects is not None else SqliteProjectAllowlistStore()
        directory = self._authorize(projects.get_project(request.project_id), request)
        try:
            sid = self._session(directory, request.session_id)
            with self._lock:
                if sid in self._active:
                    raise self._error("OpenCode session is already in use by ADA.")
                self._active[sid] = (cancel_event, {})
            try:
                outcome = self._run(sid, directory, request, projects, on_event, cancel_event)
            finally:
                with self._lock:
                    del self._active[sid]
        except _TASK_ERRORS:
            outcome = AgentEvent("error", {"message": "OpenCode request or event stream failed."})
        if outcome is not None and not cancel_event.is_set():
            on_event(outcome)

    def _run(self, sid, directory, request, projects, emit, cancel):
        session = f"/api/session/{sid}"
        may_be_running, interrupt_lock = Event(), Lock()
        interrupt_failures = []

        def conflict():
            return AgentEvent("error", {
                "session_id": sid, "message": "OpenCode session had conflicting concurrent execution.",
            })

        def interrupt():
            with interrupt_lock:
                if not may_be_running.is_set():
                    return
                may_be_running.clear()
            try:
                self._http("POST", session + "/interrupt")
            except _TRANSPORT_ERRORS:
                interrupt_failures.append(self._error(
                    "OpenCode session interruption could not be confirmed.", uncertain=True,
                ))

        try:
            with self._events(cancel, interrupt) as frames:
                if cancel.is_set():
                    return None
                if request.session_id:
                    # Re-check ownership and idleness after /api/event connects so no
                    # foreign execution can slip into the pre-subscription gap.
                    self._session(directory, sid)
                with projects.admit_task(request.project_id) as (project, mark_used):
                    self._authorize(project, request)
                    if cancel.is_set():
                        return None
                    try:
                        response = self._submit_prompt(session, request.prompt, may_be_running)
                        message_id = response.json()["data"]["id"]
                        if not isinstance(message_id, str) or not message_id:
                            raise ValueError("OpenCode prompt response did not include an inbox ID.")
                    except BaseException:
                        interrupt()
                        raise
                    mark_used()
                if cancel.is_set():
                    return None
                delivered = execution_active = foreign_in_execution = False
                previous_diff = []
                for frame in frames:
                    if cancel.is_set():
                        break
                    kind, data = frame["type"], frame["data"]
                    if data.get("sessionID") != sid:
                        continue
                    if kind == "session.execution.started":
                        if execution_active:
                            return conflict()
                        execution_active = True
                        continue
                    if kind == "session.inbox.cancelled" and data.get("inboxID") == message_id:
                        may_be_running.clear()
                        return AgentEvent("error", {
                            "session_id": sid,
                            "message": "OpenCode prompt was cancelled before execution.",
                        })
                    if kind == "session.inbox.delivered":
                        inbox_id = data.get("inboxID")
                        if inbox_id == message_id:
                            if delivered or foreign_in_execution:
                                return conflict()
                            delivered = True
                        elif delivered:
                            return conflict()
                        else:
                            foreign_in_execution = True
                        continue
                    if not delivered:
                        if kind in _TERMINAL_EVENTS:
                            execution_active = False
                            foreign_in_execution = False
                        continue
                    # Delivery and start may arrive in either order. Neither alone
                    # authorizes attributing execution events to this request.
                    if not execution_active and kind in _TOOL_EVENTS | _PERMISSION_EVENTS | _TERMINAL_EVENTS:
                        return conflict()
                    if kind in _TOOL_EVENTS:
                        emit(AgentEvent("log", {"type": kind, "id": data["id"]}))
                    elif kind in _PERMISSION_EVENTS:
                        self._permission_event(sid, kind, data, emit)
                    if kind in {"session.execution.failed", "session.execution.interrupted"}:
                        may_be_running.clear()
                        return AgentEvent("error", {"session_id": sid, "message": "OpenCode execution did not succeed."})
                    terminal = kind == "session.execution.succeeded"
                    if terminal:
                        may_be_running.clear()
                    if not cancel.is_set() and (terminal or kind in {"session.tool.success", "session.tool.failed"}):
                        try:
                            diff = self._http("GET", session + "/diff", params={"from": message_id}).json()["data"]
                            files = [item["file"] for item in diff]
                        except _TASK_ERRORS:
                            if terminal:
                                return AgentEvent("completed", {"session_id": sid, "diff_available": False})
                            raise
                        if diff != previous_diff and not cancel.is_set():
                            emit(AgentEvent("files", {"files": files}))
                            emit(AgentEvent("diff", {"diff": diff}))
                            previous_diff = diff
                    if terminal:
                        return AgentEvent("completed", {"session_id": sid})
                if not cancel.is_set():
                    raise ValueError("OpenCode event stream ended before completion.")
        finally:
            interrupt()
            if interrupt_failures:
                raise interrupt_failures[0] from None

    def _submit_prompt(self, session, prompt, may_be_running):
        try:
            response = self._http("POST", session + "/prompt", json={"text": prompt})
        except httpx.HTTPStatusError as error:
            if error.response.status_code >= 500:
                may_be_running.set()
            raise
        except _NOT_SENT:
            raise
        except (httpx.TransportError, httpx.StreamError, OSError):
            may_be_running.set()
            raise
        may_be_running.set()
        return response

    def _permission_event(self, sid, kind, data, emit):
        permission_id = data.get("id" if kind == "permission.asked" else "requestID")
        if not _opaque_id(permission_id, "per"):
            return
        with self._lock:
            cancel, pending = self._active[sid]
            if kind == "permission.replied":
                pending[permission_id] = False
                return
            if cancel.is_set() or permission_id in pending:
                return
            pending[permission_id] = True
        emit(AgentEvent("permission_asked", data))

    def reply_permission(self, decision):
        reply = {"approve": "once", "reject": "reject"}.get(decision.decision)
        with self._lock:
            for sid, (cancel, pending) in self._active.items():
                if reply and not cancel.is_set() and pending.get(decision.permission_id):
                    pending[decision.permission_id] = None  # Reply in flight; reject concurrent replies.
                    break
            else:
                raise self._error("Invalid decision or no pending OpenCode permission.", ErrorCode.PERMISSION_DENIED)
        not_sent = False
        try:
            self._http("POST", f"/api/session/{sid}/permission/{decision.permission_id}/reply", json={"decision": reply})
        except _NOT_SENT:
            not_sent = True
            raise self._error("OpenCode permission reply was not sent.", ErrorCode.NETWORK_UNAVAILABLE) from None
        except _TRANSPORT_ERRORS:
            raise self._error("OpenCode permission reply could not be confirmed.", uncertain=True) from None
        finally:
            with self._lock:
                if pending[decision.permission_id] is None:
                    pending[decision.permission_id] = not_sent

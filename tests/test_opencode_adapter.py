from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
import unittest
from unittest.mock import patch

import httpx

from ada_adapters import register_default_adapters
from ada_adapters.opencode_adapter import OpenCodeAgentAdapter
from ada_adapters.projects_sqlite import SqliteProjectAllowlistStore
from ada_core import (
    AgentPermissionDecision, AgentTaskRequest, CapabilityError, CapabilityKind, ExtensionRegistry,
)
from test_memory_prompt import ada
from test_project_allowlist import make_git_metadata


def frame(kind, **data):
    return f"data: {json.dumps({'type': kind, 'data': data})}\r\n\r\n".encode()


class BlockingStream(httpx.SyncByteStream):
    def __init__(self):
        self.closed = Event()
        self.reading = Event()

    def __iter__(self):
        yield frame("server.connected")
        self.reading.set()
        if not self.closed.wait(2):
            raise AssertionError("Cancellation did not close the SSE stream")

    def close(self):
        self.closed.set()


class OpenCodeAdapterTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        make_git_metadata(root / ".git")
        self.path = str(root)
        self.store = SqliteProjectAllowlistStore(root / "ada_state.db")
        project = self.store.add_project(root, "work")
        self.task = AgentTaskRequest(project.project_id, "work", self.path, "Change a file")
        env = dict(os.environ, OPENCODE_SERVER_PASSWORD="test-password")
        env.pop("OPENCODE_SERVER_URL", None)
        self.enterContext(patch.dict(os.environ, env, clear=True))

    def adapter(self, handler, **kwargs):
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))
        return OpenCodeAgentAdapter(client=client, project_registry=self.store, **kwargs)

    def test_rejects_remote_url_and_missing_password_without_io(self):
        for url in ("http://example.com:4096", "http://localhost@example.com", "http://localhost./",
                    "http://user:pass@localhost", "file://localhost", "http://127.0.0.1/api"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                OpenCodeAgentAdapter(base_url=url)
        with patch.dict(os.environ, {"OPENCODE_SERVER_PASSWORD": ""}), self.assertRaises(ValueError):
            OpenCodeAgentAdapter()

    def test_live_events_authorization_diff_and_explicit_permission_replies(self):
        calls, seen = [], []
        sid = "/api/session/ses_a"
        diff = [{"file": "note.txt", "patch": "+hello", "status": "added", "additions": 1, "deletions": 0}]
        stream = b": heartbeat\r\n\r\n" + b"".join((
            frame("server.connected"), frame("session.execution.started", sessionID="ses_a"),
            frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a"),
            frame("permission.asked", sessionID="ses_other", id="per_foreign"),
            frame("session.tool.called", sessionID="ses_a", id="call_a"),
            frame("permission.asked", sessionID="ses_a", id="per_a", action="edit", resources=["note.txt"]),
            frame("permission.asked", sessionID="ses_a", id="per_b", action="edit", resources=["other.txt"]),
            frame("session.tool.success", sessionID="ses_a", id="call_a"),
            frame("session.execution.succeeded", sessionID="ses_a"),
        ))

        def serve(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertEqual(request.headers["authorization"], "Basic b3BlbmNvZGU6dGVzdC1wYXNzd29yZA==")
            path = request.url.path
            body = json.loads(request.content) if request.content else None
            calls.append((request.method, path, body))
            if path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
            if path == "/api/event":
                self.assertEqual(request.headers["accept"], "text/event-stream")
                return httpx.Response(200, content=stream, headers={"content-type": "text/event-stream"})
            if path == sid + "/prompt":
                return httpx.Response(200, json={"data": {"id": "msg_a"}})
            if path == sid + "/diff":
                self.assertEqual(request.url.params["from"], "msg_a")
                return httpx.Response(200, json={"data": diff})
            if path in (sid + "/permission/per_a/reply", sid + "/permission/per_b/reply"):
                if path.endswith("/per_a/reply") and calls.count((request.method, path, body)) == 1:
                    raise httpx.ConnectError("Not sent", request=request)
                return httpx.Response(204)
            self.fail(path)

        adapter = self.adapter(serve, base_url="http://localhost:4096")

        def observe(event):
            seen.append(event)
            if event.kind == "permission_asked":
                permission_id = event.payload["id"]
                decision = AgentPermissionDecision(permission_id, "approve" if permission_id == "per_a" else "reject")
                if permission_id == "per_a":
                    with self.assertRaises(CapabilityError):
                        adapter.reply_permission(decision)
                adapter.reply_permission(decision)

        adapter.run_task(self.task, on_event=observe, cancel_event=Event())
        self.assertEqual([item.kind for item in seen],
                         ["log", "permission_asked", "permission_asked", "log", "files", "diff", "completed"])
        self.assertEqual(seen[-3].payload, {"files": ["note.txt"]})
        self.assertEqual(seen[-2].payload, {"diff": diff})
        self.assertEqual(calls[:3], [
            ("POST", "/api/session", {"location": {"directory": self.path}}),
            ("GET", "/api/event", None), ("POST", sid + "/prompt", {"text": self.task.prompt}),
        ])
        self.assertIn(("POST", sid + "/permission/per_a/reply", {"decision": "once"}), calls)
        self.assertIn(("POST", sid + "/permission/per_b/reply", {"decision": "reject"}), calls)
        for permission_id in ("per_a", "per_foreign"):
            with self.assertRaises(CapabilityError):
                adapter.reply_permission(AgentPermissionDecision(permission_id, "approve"))

    def test_rejects_unlisted_project_mismatched_session_and_redirect(self):
        transport = unittest.mock.Mock(side_effect=AssertionError("Unexpected HTTP request"))
        adapter = self.adapter(transport)
        task = AgentTaskRequest("unknown", "work", self.path, "Change a file")
        with self.assertRaises(CapabilityError):
            adapter.run_task(task, on_event=lambda _: None, cancel_event=Event())
        with self.assertRaisesRegex(CapabilityError, "Project is not authorized."):
            adapter.run_task(replace(self.task, project_alias="other"), on_event=self.fail, cancel_event=Event())
        with patch("ada_adapters.opencode_adapter.project_root", return_value=Path(self.path.swapcase())):
            with self.assertRaises(CapabilityError):
                adapter.run_task(self.task, on_event=lambda _: None, cancel_event=Event())
        transport.assert_not_called()

        seen, calls = [], []

        def serve(request):
            calls.append(request.url.path)
            if request.url.path == "/api/session/ses_other":
                return httpx.Response(200, json={"data": {"id": "ses_other", "location": {"directory": "/"}}})
            self.assertEqual(request.url.path, "/api/session")
            return httpx.Response(307, headers={"location": "http://example.com/session"})

        adapter = self.adapter(serve)
        task = AgentTaskRequest(self.task.project_id, "work", self.path, "Do not send", "ses_other")
        with self.assertRaises(CapabilityError):
            adapter.run_task(task, on_event=seen.append, cancel_event=Event())
        adapter.run_task(self.task, on_event=seen.append, cancel_event=Event())
        self.assertEqual(calls, ["/api/session/ses_other", "/api/session"])
        self.assertEqual([event.kind for event in seen], ["error"])

    def test_cancellation_closes_silent_stream_and_interrupts_session(self):
        cancel, stream, calls, seen = Event(), BlockingStream(), [], []

        def serve(request):
            calls.append(request.url.path)
            if request.url.path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
            if request.url.path == "/api/event":
                return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"data": {"id": "msg_a"}, "interrupted": True})

        def cancel_during_read():
            if stream.reading.wait(2):
                cancel.set()

        timer = Timer(0, cancel_during_read)
        timer.start()
        try:
            self.adapter(serve).run_task(self.task, on_event=seen.append, cancel_event=cancel)
        finally:
            timer.join()
        self.assertTrue(stream.closed.is_set())
        self.assertEqual(calls, ["/api/session", "/api/event", "/api/session/ses_a/prompt",
                                 "/api/session/ses_a/interrupt"])
        self.assertEqual([event.kind for event in seen], [])

    def test_default_registration_exposes_agent_in_estado_without_i_o(self):
        with patch("socket.socket.connect", side_effect=AssertionError("Unexpected network I/O")), \
             patch("subprocess.Popen", side_effect=AssertionError("Unexpected process launch")):
            registry = ExtensionRegistry()
            register_default_adapters(registry)
            result = ada.create_session("local", registry, headless=True).handle_text("/estado")
        self.assertIn("agent.opencode | yes | yes | yes | yes | READY", result.text)
        self.assertIn("agent.opencode", {row.extension_id for row in registry.diagnostics()
                                         if row.capability == CapabilityKind.AGENT})

    def test_rejected_prompt_leaves_db_unchanged_and_does_not_interrupt(self):
        sid, calls, seen = "/api/session/ses_shared", [], []

        def serve(request):
            path = request.url.path
            calls.append(path)
            if path == sid:
                return httpx.Response(200, json={"data": {"id": "ses_shared", "location": {"directory": self.path}}})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected"))
            if path == sid + "/prompt":
                return httpx.Response(403)
            if path == sid + "/interrupt":
                return httpx.Response(204)
            self.fail(path)

        db = Path(self.path) / "ada_state.db"
        before = db.read_bytes()
        with patch("ada_adapters.projects_sqlite._now", return_value="2030-01-01T00:00:00.000000+00:00"):
            self.adapter(serve).run_task(
                replace(self.task, session_id="ses_shared"), on_event=seen.append, cancel_event=Event(),
            )
        self.assertEqual([event.kind for event in seen], ["error"])
        self.assertEqual((calls, db.read_bytes()), ([sid, "/api/event", sid, sid + "/prompt"], before))

    def test_cancel_interrupts_without_waiting_for_the_sse_read(self):
        release, interrupted, cancel = Event(), Event(), Event()

        class StalledStream(BlockingStream):
            def __iter__(self):
                yield frame("server.connected")
                self.reading.set()
                if not release.wait(4):
                    raise AssertionError("Test did not release the SSE reader")

        stream = StalledStream()

        def serve(request):
            path = request.url.path
            if path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
            if path == "/api/event":
                return httpx.Response(200, stream=stream)
            if path == "/api/session/ses_a/prompt":
                return httpx.Response(200, json={"data": {"id": "msg_a"}})
            if path == "/api/session/ses_a/interrupt":
                interrupted.set()
                return httpx.Response(204)
            self.fail(path)

        adapter, seen = self.adapter(serve), []
        worker = Thread(target=adapter.run_task, args=(self.task,),
                        kwargs={"on_event": seen.append, "cancel_event": cancel})
        worker.start()
        try:
            self.assertTrue(stream.reading.wait(2))
            cancel.set()
            self.assertTrue(interrupted.wait(1), "Interrupt waited for the stalled SSE read")
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertTrue(stream.closed.is_set())
        self.assertEqual(seen, [])

    def test_admitted_prompt_survives_foreign_failure_revocation_and_missing_diff(self):
        sid, seen = "/api/session/ses_a", []
        removal_started, removed = Event(), Event()

        def revoke():
            removal_started.set()
            if self.store.remove_project(self.task.project_id):
                removed.set()

        def serve(request):
            path = request.url.path
            if path == sid:
                return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected") +
                                      frame("session.execution.started", sessionID="ses_a") +
                                      frame("session.execution.failed", sessionID="ses_a") +
                                      frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a") +
                                      frame("session.execution.started", sessionID="ses_a") +
                                      frame("session.execution.succeeded", sessionID="ses_a"))
            if path == sid + "/prompt":
                worker.start()
                self.assertTrue(removal_started.wait(1))
                self.assertFalse(removed.wait(0.15), "Revocation won while admission was still in flight")
                return httpx.Response(200, json={"data": {"id": "msg_a"}})
            self.assertEqual(path, sid + "/diff")
            return httpx.Response(500)

        worker = Thread(target=revoke)
        try:
            adapter = self.adapter(serve)
            adapter.run_task(replace(self.task, session_id="ses_a"), on_event=seen.append, cancel_event=Event())
        finally:
            if worker.ident is not None:
                worker.join(2)
        self.assertTrue(removed.is_set())
        self.assertEqual([event.kind for event in seen], ["completed"])
        self.assertEqual(seen[0].payload, {"session_id": "ses_a", "diff_available": False})

    def test_session_accepts_equivalent_casing_and_rejects_distinct_root(self):
        other = Path(self.enterContext(TemporaryDirectory())).resolve()
        make_git_metadata(other / ".git")
        reported = self.path.swapcase() if os.name == "nt" else self.path
        seen = []

        def serve_ok(request):
            path = request.url.path
            if path == "/api/session/ses_case":
                return httpx.Response(200, json={"data": {"id": "ses_case", "location": {"directory": reported}}})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected") +
                                      frame("session.execution.started", sessionID="ses_case") +
                                      frame("session.inbox.delivered", sessionID="ses_case", inboxID="msg_case") +
                                      frame("session.execution.succeeded", sessionID="ses_case"))
            if path == "/api/session/ses_case/prompt":
                return httpx.Response(200, json={"data": {"id": "msg_case"}})
            if path == "/api/session/ses_case/diff":
                return httpx.Response(200, json={"data": []})
            self.fail(path)

        self.adapter(serve_ok).run_task(
            replace(self.task, session_id="ses_case"), on_event=seen.append, cancel_event=Event(),
        )
        self.assertEqual([(e.kind, e.payload) for e in seen], [("completed", {"session_id": "ses_case"})])

        def serve_distinct(request):
            self.assertEqual(request.url.path, "/api/session/ses_other")
            return httpx.Response(200, json={"data": {"id": "ses_other", "location": {"directory": str(other)}}})

        with self.assertRaises(CapabilityError):
            self.adapter(serve_distinct).run_task(
                replace(self.task, session_id="ses_other"), on_event=lambda _: None, cancel_event=Event(),
            )

    def test_conflicting_concurrent_execution_and_cancelled_prompt_fail_closed(self):
        cases = [
            ("foreign_after_delivery", b"".join((
                frame("server.connected"),
                frame("session.execution.started", sessionID="ses_a"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_foreign"),
                frame("session.execution.succeeded", sessionID="ses_a"),
            )), True),
            ("foreign_active_at_delivery", b"".join((
                frame("server.connected"),
                frame("session.execution.started", sessionID="ses_a"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_foreign"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a"),
                frame("session.execution.succeeded", sessionID="ses_a"),
            )), True),
            ("duplicate_execution_started", b"".join((
                frame("server.connected"),
                frame("session.execution.started", sessionID="ses_a"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a"),
                frame("session.execution.started", sessionID="ses_a"),
                frame("session.execution.succeeded", sessionID="ses_a"),
            )), True),
            ("unobserved_start", b"".join((
                frame("server.connected"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a"),
                frame("permission.asked", sessionID="ses_a", id="per_a", action="edit", resources=[]),
                frame("session.execution.succeeded", sessionID="ses_a"),
            )), True),
            ("second_start_before_delivery", b"".join((
                frame("server.connected"),
                frame("session.execution.started", sessionID="ses_a"),
                frame("session.execution.started", sessionID="ses_a"),
                frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a"),
                frame("session.execution.succeeded", sessionID="ses_a"),
            )), True),
            ("inbox_cancelled", b"".join((
                frame("server.connected"),
                frame("session.inbox.cancelled", sessionID="ses_a", inboxID="msg_a"),
            )), False),
        ]
        for label, stream, expect_interrupt in cases:
            with self.subTest(case=label):
                calls, seen = [], []

                def serve(request, stream=stream, calls=calls):
                    path = request.url.path
                    calls.append(path)
                    if path == "/api/session/ses_a":
                        return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
                    if path == "/api/event":
                        return httpx.Response(200, content=stream)
                    if path == "/api/session/ses_a/prompt":
                        return httpx.Response(200, json={"data": {"id": "msg_a"}})
                    if path == "/api/session/ses_a/diff":
                        return httpx.Response(200, json={"data": []})
                    if path == "/api/session/ses_a/interrupt":
                        return httpx.Response(204)
                    self.fail(path)

                self.adapter(serve).run_task(
                    replace(self.task, session_id="ses_a"), on_event=seen.append, cancel_event=Event(),
                )
                self.assertEqual([e.kind for e in seen], ["error"])
                self.assertEqual(seen[0].payload.get("session_id"), "ses_a")
                self.assertEqual("/api/session/ses_a/interrupt" in calls, expect_interrupt)
                self.assertNotIn("/api/session/ses_a/diff", calls)

    def test_terminal_diff_stream_or_os_error_preserves_completed_event(self):
        for exc in (httpx.StreamError("truncated"), OSError("connection reset")):
            with self.subTest(exc=type(exc).__name__):
                seen = []

                def serve(request, exc=exc):
                    path = request.url.path
                    if path == "/api/session":
                        return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
                    if path == "/api/event":
                        return httpx.Response(200, content=frame("server.connected") +
                                              frame("session.execution.started", sessionID="ses_a") +
                                              frame("session.inbox.delivered", sessionID="ses_a", inboxID="msg_a") +
                                              frame("session.execution.succeeded", sessionID="ses_a"))
                    if path == "/api/session/ses_a/prompt":
                        return httpx.Response(200, json={"data": {"id": "msg_a"}})
                    if path == "/api/session/ses_a/diff":
                        raise exc
                    self.fail(path)

                self.adapter(serve).run_task(self.task, on_event=seen.append, cancel_event=Event())
                self.assertEqual([(e.kind, e.payload) for e in seen],
                                 [("completed", {"session_id": "ses_a", "diff_available": False})])

    def test_reused_session_rechecks_idleness_after_subscribe(self):
        calls, session_checks = [], 0

        def serve(request):
            nonlocal session_checks
            path = request.url.path
            calls.append(path)
            if path == "/api/session/ses_a":
                session_checks += 1
                times = {"busy": 0, "idle": 1} if session_checks == 1 else {"busy": 2, "idle": 1}
                return httpx.Response(200, json={"data": {
                    "id": "ses_a", "location": {"directory": self.path}, "time": times,
                }})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected"))
            self.fail(f"Unexpected request after busy re-check: {path}")

        with self.assertRaisesRegex(CapabilityError, "already running"):
            self.adapter(serve).run_task(
                replace(self.task, session_id="ses_a"), on_event=self.fail, cancel_event=Event(),
            )
        self.assertEqual(calls, ["/api/session/ses_a", "/api/event", "/api/session/ses_a"])

    def test_uncertain_prompt_interrupts_before_releasing_admission_gate(self):
        removal_started, removed, interrupted = Event(), Event(), Event()
        order, seen = [], []

        def revoke():
            removal_started.set()
            if self.store.remove_project(self.task.project_id):
                order.append("removed")
                removed.set()

        def serve(request):
            path = request.url.path
            if path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_a", "location": {"directory": self.path}}})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected"))
            if path == "/api/session/ses_a/prompt":
                worker.start()
                self.assertTrue(removal_started.wait(1))
                self.assertFalse(removed.wait(0.1), "Revocation won before uncertain prompt timed out")
                raise httpx.ReadTimeout("Timed out after sending", request=request)
            if path == "/api/session/ses_a/interrupt":
                self.assertFalse(removed.is_set(), "Gate released before interruption attempt")
                order.append("interrupted")
                interrupted.set()
                return httpx.Response(204)
            self.fail(path)

        worker = Thread(target=revoke)
        try:
            self.adapter(serve).run_task(self.task, on_event=seen.append, cancel_event=Event())
        finally:
            if worker.ident is not None:
                worker.join(2)
        self.assertTrue(interrupted.is_set())
        self.assertTrue(removed.is_set())
        self.assertEqual(order, ["interrupted", "removed"])
        self.assertEqual([e.kind for e in seen], ["error"])

        project = self.store.add_project(self.path, "work")
        uncertain_task = replace(self.task, project_id=project.project_id)

        def serve_unconfirmed(request):
            path = request.url.path
            if path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_b", "location": {"directory": self.path}}})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected"))
            if path == "/api/session/ses_b/prompt":
                raise httpx.ReadTimeout("Timed out", request=request)
            if path == "/api/session/ses_b/interrupt":
                raise httpx.ConnectError("Interrupt unreachable", request=request)
            self.fail(path)

        with self.assertRaises(CapabilityError) as ctx:
            self.adapter(serve_unconfirmed).run_task(uncertain_task, on_event=self.fail, cancel_event=Event())
        self.assertTrue(ctx.exception.side_effect_uncertain)

        null_id_calls, null_id_seen = [], []

        def serve_null_id(request):
            path = request.url.path
            null_id_calls.append(path)
            if path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_c", "location": {"directory": self.path}}})
            if path == "/api/event":
                return httpx.Response(200, content=frame("server.connected") +
                                      frame("session.execution.started", sessionID="ses_c") +
                                      frame("session.inbox.delivered", sessionID="ses_c") +
                                      frame("session.execution.succeeded", sessionID="ses_c"))
            if path == "/api/session/ses_c/prompt":
                return httpx.Response(200, json={"data": {"id": None}})
            if path == "/api/session/ses_c/interrupt":
                return httpx.Response(204)
            self.fail(path)

        self.adapter(serve_null_id).run_task(uncertain_task, on_event=null_id_seen.append, cancel_event=Event())
        self.assertEqual([e.kind for e in null_id_seen], ["error"])
        self.assertIn("/api/session/ses_c/interrupt", null_id_calls)

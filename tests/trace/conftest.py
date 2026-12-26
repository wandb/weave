"""Shared fixtures for trace tests."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import Mock

import httpx
import pytest

import weave
from tests.trace.test_utils import FailingSaveType, failing_load, failing_save
from weave.trace import util as trace_util
from weave.trace import weave_init
from weave.trace.context import weave_client_context
from weave.trace.serialization import serializer
from weave.trace_server_bindings import remote_http_trace_server
from weave.wandb_interface.auth import ApiKeyCredentials


@pytest.fixture(autouse=True)
def reset_logged_once_messages():
    """The memo of what log_once already said would silence later tests."""
    trace_util.logged_messages.clear()
    yield
    trace_util.logged_messages.clear()


@pytest.fixture
def failing_serializer():
    """Register a serializer that always fails, and clean up after the test."""
    serializer.register_serializer(FailingSaveType, failing_save, failing_load)
    yield FailingSaveType
    serializer.SERIALIZERS[:] = [
        s for s in serializer.SERIALIZERS if s.target_class is not FailingSaveType
    ]


@pytest.fixture
def versioned_trace_server(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[dict[str, str], Mock, Mock]]:
    """Run SDK init against a mock HTTP transport with mutable server versions."""
    server_info = {
        "min_required_weave_python_version": "0.0.0",
        "trace_server_version": "1.0.0",
    }
    servers: list[remote_http_trace_server.RemoteHTTPTraceServer] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/server_info":
            return httpx.Response(200, json=server_info)

        return httpx.Response(200, json={"digest": "test-digest"})

    def start_batching(server: remote_http_trace_server.RemoteHTTPTraceServer) -> None:
        servers.append(server)
        start_batching_original(server)

    start_batching_original = (
        remote_http_trace_server.RemoteHTTPTraceServer.start_batching
    )
    transport = Mock(side_effect=respond)
    ensure_project = Mock(side_effect=lambda entity, project: {"project_name": project})
    monkeypatch.setenv("WF_TRACE_SERVER_URL", "https://test.trace.server")
    monkeypatch.setenv("WEAVE_IMPLICITLY_PATCH_INTEGRATIONS", "false")
    monkeypatch.setenv("WEAVE_USE_SERVER_CACHE", "false")
    monkeypatch.setenv("WEAVE_ENABLE_WAL", "false")
    monkeypatch.delenv("WEAVE_DISABLED", raising=False)
    monkeypatch.setattr(weave_client_context, "_global_weave_client", None)
    monkeypatch.setattr(weave_init, "MIN_TRACE_SERVER_VERSION", "1.0.0")
    monkeypatch.setattr(
        weave_init, "get_wandb_auth_context", lambda: ApiKeyCredentials("test-key")
    )
    monkeypatch.setattr(weave_init, "get_username", lambda: "test-user")
    monkeypatch.setattr(
        weave_init.init_message, "print_init_message", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        remote_http_trace_server,
        "DefaultHttpxClient",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(transport)),
    )
    monkeypatch.setattr(
        remote_http_trace_server.project_creator,
        "ensure_project_exists",
        ensure_project,
    )
    monkeypatch.setattr(
        remote_http_trace_server.RemoteHTTPTraceServer, "start_batching", start_batching
    )

    try:
        yield server_info, transport, ensure_project
    finally:
        weave.finish()
        for server in servers:
            for processor in (
                server.get_call_processor(),
                server.get_feedback_processor(),
            ):
                if processor is not None:
                    processor.stop_accepting_new_work_and_flush_queue()

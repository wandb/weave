"""Tests for trace server version checking."""

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

import weave
from weave.durability import wal_manager
from weave.trace import weave_init
from weave.trace.context import weave_client_context
from weave.trace.init_message import check_min_trace_server_version
from weave.trace.refs import ObjectRef
from weave.trace.weave_client import WeaveClient

TEST_SERVER_URL = "https://test.trace.server"
MIN_SERVER_VERSION = "1.0.0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("use_calls_complete", "call_endpoint"),
    [
        pytest.param(
            "true", "/v2/test-entity/test-project/calls/complete", id="calls_complete"
        ),
        pytest.param("false", "/call/upsert_batch", id="legacy_batch"),
    ],
)
@pytest.mark.parametrize("disabled_by", ["client_version", "server_version", "setting"])
async def test_init_disabled_blocks_writes_and_can_reenable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    disabled_by: str,
    use_calls_complete: str,
    call_endpoint: str,
    versioned_trace_server: tuple[dict[str, str], mock.Mock, mock.Mock],
) -> None:
    server_info, transport, ensure_project = versioned_trace_server
    monkeypatch.setenv("WEAVE_USE_CALLS_COMPLETE", use_calls_complete)
    if disabled_by == "client_version":
        server_info["min_required_weave_python_version"] = "999.0.0"
    elif disabled_by == "server_version":
        server_info["trace_server_version"] = "0.0.0"
    elif disabled_by == "setting":
        monkeypatch.setenv("WEAVE_DISABLED", "true")
    else:
        raise AssertionError(disabled_by)

    monkeypatch.setenv("WEAVE_ENABLE_WAL", "true")
    monkeypatch.setenv("WEAVE_DISABLE_WAL_SENDER", "false")
    wal_root = tmp_path / "wal"
    monkeypatch.setattr(wal_manager, "WAL_ROOT", str(wal_root))
    monkeypatch.setattr(weave_init, "_setup_conversation_tracing", lambda *args: None)

    @weave.op
    def increment(value: int) -> int:
        return value + 1

    @weave.op
    async def increment_async(value: int) -> int:
        return value + 1

    @weave.op
    def generate() -> Iterator[int]:
        yield 3

    @weave.op
    async def generate_async() -> AsyncIterator[int]:
        yield 3

    disabled_client = weave.init("test-entity/test-project")
    init_paths = [call.args[0].url.path for call in transport.call_args_list]
    assert init_paths == ([] if disabled_by == "setting" else ["/server_info"])
    ensure_project.assert_not_called()
    assert not wal_root.exists()
    monkeypatch.delenv("WEAVE_DISABLED", raising=False)
    transport.reset_mock()
    assert increment(2) == 3
    assert await increment_async(2) == 3
    values = list(generate())
    async_values = [value async for value in generate_async()]
    assert values == async_values == [3]
    assert [type(value) for value in values + async_values] == [int, int]
    ref = weave.publish(
        Image.new("RGB", (1, 1)), name="image", tags=["test"], aliases=["test"]
    )
    assert ref == ObjectRef(
        entity="DISABLED", project="DISABLED", name="image", _digest="DISABLED"
    )
    disabled_client.flush()
    transport.assert_not_called()

    server_info["min_required_weave_python_version"] = "0.0.0"
    server_info["trace_server_version"] = MIN_SERVER_VERSION
    monkeypatch.setenv("WEAVE_ENABLE_WAL", "false")
    client = weave.init("test-entity/test-project")
    transport.reset_mock()
    output, active_call = increment.call(4)
    assert output == 5
    assert await increment_async(4) == 5
    client.flush()
    paths = {call.args[0].url.path for call in transport.call_args_list}
    assert paths == {
        "/obj/create",
        "/file/create",
        call_endpoint,
    }

    transport.reset_mock()
    disabled_call = disabled_client.create_call("retained-client", {}, use_stack=False)
    disabled_client.finish_call(active_call, output)
    disabled_client.flush()
    assert disabled_call.id is None
    transport.assert_not_called()


@pytest.mark.parametrize("replacement_compatible", [False, True])
def test_publish_uses_original_client_during_reinit(
    monkeypatch: pytest.MonkeyPatch,
    *,
    replacement_compatible: bool,
    versioned_trace_server: tuple[dict[str, str], mock.Mock, mock.Mock],
) -> None:
    server_info, transport, _ = versioned_trace_server
    monkeypatch.setattr(weave_init, "_setup_conversation_tracing", lambda *args: None)
    with pytest.raises(weave_client_context.WeaveInitError, match="You must call"):
        weave.publish({"value": 1}, name="example")

    original = weave.init("test-entity/original")
    get_client = weave_client_context.get_weave_client
    replaced = False

    def switch_after_read() -> WeaveClient | None:
        nonlocal replaced
        snapshot = get_client()
        if not replaced:
            replaced = True
            if not replacement_compatible:
                server_info["min_required_weave_python_version"] = "999.0.0"
            weave.init("other-entity/replacement")
            transport.reset_mock()

        return snapshot

    monkeypatch.setattr(weave_client_context, "get_weave_client", switch_after_read)
    ref = weave.publish({"value": 2}, name="example")
    assert (ref.entity, ref.project, ref.digest) == (
        "test-entity",
        "original",
        "test-digest",
    )
    original.flush()
    requests = [call.args[0] for call in transport.call_args_list]
    assert [request.url.path for request in requests] == ["/obj/create"]
    request = requests[0]
    assert json.loads(request.content)["obj"]["project_id"] == "test-entity/original"


class TestCheckMinTraceServerVersion:
    """Test check_min_trace_server_version with various client/server version combinations."""

    # Client has no requirement (MIN_TRACE_SERVER_VERSION = None)

    def test_client_none_server_none(self):
        """Client has no requirement, server doesn't report version -> compatible."""
        result = check_min_trace_server_version(
            trace_server_version=None,
            min_required_version=None,
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is True

    def test_client_none_server_has_value(self):
        """Client has no requirement, server reports a version -> compatible."""
        result = check_min_trace_server_version(
            trace_server_version="1.0.0",
            min_required_version=None,
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is True

    # Client has a requirement (MIN_TRACE_SERVER_VERSION = "0.5.0")

    def test_client_has_value_server_none(self):
        """Client requires version, server doesn't report -> incompatible."""
        result = check_min_trace_server_version(
            trace_server_version=None,
            min_required_version="0.5.0",
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is False

    def test_client_has_value_server_too_low(self):
        """Client requires version, server version is too low -> incompatible."""
        result = check_min_trace_server_version(
            trace_server_version="0.3.0",
            min_required_version="0.5.0",
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is False

    def test_client_has_value_server_exact_match(self):
        """Client requires version, server version matches exactly -> compatible."""
        result = check_min_trace_server_version(
            trace_server_version="0.5.0",
            min_required_version="0.5.0",
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is True

    def test_client_has_value_server_higher(self):
        """Client requires version, server version exceeds requirement -> compatible."""
        result = check_min_trace_server_version(
            trace_server_version="1.0.0",
            min_required_version="0.5.0",
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is True

    # Edge cases

    def test_prerelease_version_comparison(self):
        """Pre-release versions are lower than release versions."""
        # 0.5.0-dev0 < 0.5.0, so if client requires 0.5.0, server at 0.5.0-dev0 should fail
        result = check_min_trace_server_version(
            trace_server_version="0.5.0-dev0",
            min_required_version="0.5.0",
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is False

    def test_prerelease_requirement_satisfied_by_release(self):
        """Release version satisfies pre-release requirement."""
        # 0.5.0 > 0.5.0-dev0, so server at 0.5.0 satisfies client requiring 0.5.0-dev0
        result = check_min_trace_server_version(
            trace_server_version="0.5.0",
            min_required_version="0.5.0-dev0",
            trace_server_url=TEST_SERVER_URL,
        )
        assert result is True

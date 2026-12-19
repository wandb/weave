"""Exercise Decisions through the OpenAI client and its HTTP transport."""

from __future__ import annotations

import asyncio
import builtins
import json
import re
import sys
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import openai
import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from weave.conversation import Conversation
from weave.integrations.openai.openai_sdk import get_openai_patcher
from weave.trace.settings import override_settings

pytest.importorskip("openai.resources.decisions")
httpx2 = pytest.importorskip("httpx2")

_CASE = {
    "request": {
        "model": "gpt-6-luna",
        "input": "The text contains a quoted string.",
        "questions": [
            {"type": "predicate", "name": "urgent", "instructions": "Is this urgent?"},
            {
                "type": "predicate",
                "instructions": "Can you determine the author’s age?",
            },
            {
                "type": "choice",
                "name": "flag",
                "instructions": "Choose between a boolean and a string.",
                "choices": [{"value": False}, {"value": "false"}],
            },
        ],
    },
    "response": {
        "model": "gpt-6-luna",
        "answers": [
            {"type": "predicate", "name": "urgent", "probability": 0},
            {"type": "refusal", "name": None},
            {
                "type": "choice",
                "name": "flag",
                "choice": False,
                "confidence": 0.8,
                "probabilities": [
                    {"value": False, "probability": 0.8},
                    {"value": "false", "probability": 0.2},
                ],
            },
        ],
        "usage": {
            "input_tokens": 159,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 159,
        },
    },
}
_REQUEST = _CASE["request"]
_RESPONSE = _CASE["response"]


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    monkeypatch.delenv(
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", raising=False
    )
    sink = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(sink))
    monkeypatch.setattr(otel_trace, "_TRACER_PROVIDER", provider)
    patcher = get_openai_patcher()
    patcher.attempt_patch()
    try:
        with override_settings(capture_client_info=False, capture_system_info=False):
            yield sink
    finally:
        patcher.undo_patch()
        provider.shutdown()


def _client(handler: Any) -> openai.OpenAI:
    return openai.OpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


def _ok(request: Any) -> Any:
    return httpx2.Response(200, json=_RESPONSE)


def _chat(exporter: InMemorySpanExporter) -> dict[str, Any]:
    spans = exporter.get_finished_spans()
    (chat,) = [s for s in spans if s.attributes.get("gen_ai.operation.name") == "chat"]
    return dict(chat.attributes)


def test_decisions_round_trip(exporter: InMemorySpanExporter) -> None:
    requests = []

    def respond(request: Any) -> Any:
        requests.append(json.loads(request.content))
        return _ok(request)

    get_openai_patcher().undo_patch()
    with _client(respond) as client:
        baseline = client.decisions.create(**_REQUEST)
    get_openai_patcher().attempt_patch()
    get_openai_patcher().attempt_patch()
    with (
        _client(respond) as client,
        Conversation(agent_name="test") as conversation,
        conversation.start_turn(),
    ):
        result = client.decisions.create(**_REQUEST)
    assert requests == [_REQUEST, _REQUEST]
    assert result == baseline
    chat, turn = exporter.get_finished_spans()
    assert chat.parent.span_id == turn.context.span_id
    assert "openai.decisions.questions" not in turn.attributes
    attrs = _chat(exporter)
    assert attrs["weave.integration.operation"] == "openai.decisions.create"
    assert attrs["gen_ai.provider.name"] == "openai"
    assert (
        attrs["gen_ai.request.model"] == attrs["gen_ai.response.model"] == "gpt-6-luna"
    )
    assert "gen_ai.response.id" not in attrs
    assert attrs["gen_ai.output.type"] == "json"
    assert (
        attrs["gen_ai.usage.input_tokens"] == attrs["gen_ai.usage.total_tokens"] == 159
    )
    assert attrs.get("gen_ai.usage.output_tokens", 0) == 0
    assert json.loads(attrs["openai.decisions.questions"]) == _REQUEST["questions"]
    parts = json.loads(attrs["gen_ai.output.messages"])[0]["parts"]
    answers = json.loads(parts[0]["content"])
    assert answers == _RESPONSE["answers"]
    assert answers[2]["choice"] is False


@pytest.mark.parametrize(
    "usage",
    [None, {**_RESPONSE["usage"], "output_tokens_details": {"reasoning_tokens": None}}],
)
def test_decisions_partial_usage(exporter: InMemorySpanExporter, usage: Any) -> None:
    with _client(
        lambda _: httpx2.Response(200, json={**_RESPONSE, "usage": usage})
    ) as client:
        result = client.decisions.create(**_REQUEST)
    assert result.answers[2].choice is False
    attrs = _chat(exporter)
    assert attrs["gen_ai.response.model"] == _RESPONSE["model"]
    assert attrs["gen_ai.output.type"] == "json"
    parts = json.loads(attrs["gen_ai.output.messages"])[0]["parts"]
    assert json.loads(parts[0]["content"]) == _RESPONSE["answers"]
    if usage is not None:
        assert attrs["gen_ai.usage.input_tokens"] == 159


def test_decisions_history_and_override(exporter: InMemorySpanExporter) -> None:
    history = [
        {"role": "system", "content": "first"},
        {
            "role": "user",
            "content": [
                {
                    "type": "input_json",
                    "data": {
                        "type": "input_image",
                        "label": False,
                        "nested": [
                            {
                                "api_key": "secret",
                                "apiKey": "secret",
                                "x-api-key": "secret",
                                "password": "secret",
                                "access_token": "secret",
                                "clientSecret": "secret",
                                "token": "secret",
                                "refresh_token": "secret",
                                "Secret": "secret",
                                "private_key": "secret",
                                "cookie": "secret",
                                "set-cookie": "secret",
                                "x-auth-token": "secret",
                                "token_count": 3,
                            }
                        ],
                    },
                },
                {"type": "input_image", "image_url": "secret"},
            ],
        },
        {"role": "developer", "content": [{"type": "input_text", "text": "second"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "refusal", "refusal": "no"},
                {"type": "output_text", "text": "next"},
            ],
        },
        {"type": "function_call", "call_id": "a", "name": "foo", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "a", "output": "ok"},
        {"type": "custom_tool_call", "call_id": "b", "name": "bar", "input": "args"},
        {
            "type": "custom_tool_call_output",
            "call_id": "b",
            "output": [
                {"type": "input_text", "text": "done"},
                {"type": "input_json", "data": {"image_url": "secret"}},
                {"type": "input_image", "image_url": "secret"},
            ],
        },
        {
            "type": "function_call",
            "call_id": "bad",
            "name": "fn",
            "arguments": {"image_url": "secret"},
        },
    ]
    questions = [
        {
            "type": "score",
            "instructions": "Rate",
            "levels": [{"label": "low"}, {"label": "high"}],
        }
    ]
    answers = [
        {
            "type": "score",
            "score": 1,
            "confidence": 1,
            "probabilities": [{"label": "high", "value": 1, "probability": 1}],
        }
    ]

    def respond(request: Any) -> Any:
        assert json.loads(request.content)["input"] == history
        usage = {
            **_RESPONSE["usage"],
            "input_tokens_details": {"cached_tokens": 10, "cache_write_tokens": 4},
            "output_tokens": 3,
            "output_tokens_details": {"reasoning_tokens": 2},
            "total_tokens": 162,
        }
        return httpx2.Response(
            200, json={**_RESPONSE, "answers": answers, "usage": usage}
        )

    with _client(respond) as client:
        client.decisions.create(
            **_REQUEST,
            extra_body={
                "input": history,
                "questions": questions,
                "model": "override",
                "other": "secret",
            },
        )
    attrs = _chat(exporter)
    assert attrs["gen_ai.usage.cache_read.input_tokens"] == 10
    assert attrs["gen_ai.usage.cache_write.input_tokens"] == 4
    assert attrs["gen_ai.usage.reasoning.output_tokens"] == 2
    assert attrs["gen_ai.usage.total_tokens"] == 162
    assert all("secret" not in span.to_json() for span in exporter.get_finished_spans())
    assert attrs["gen_ai.request.model"] == "override"
    assert json.loads(attrs["openai.decisions.questions"]) == questions
    assert (
        json.loads(
            json.loads(attrs["gen_ai.output.messages"])[0]["parts"][0]["content"]
        )
        == answers
    )
    assert [
        part["content"] for part in json.loads(attrs["gen_ai.system_instructions"])
    ] == ["first", "second"]
    user, assistant, call, result, custom, output = json.loads(
        attrs["gen_ai.input.messages"]
    )
    assert json.loads(user["parts"][0]["content"]) == {
        "type": "input_image",
        "label": False,
        "nested": [
            {
                "api_key": "REDACTED",
                "apiKey": "REDACTED",
                "x-api-key": "REDACTED",
                "password": "REDACTED",
                "access_token": "REDACTED",
                "clientSecret": "REDACTED",
                "token": "REDACTED",
                "refresh_token": "REDACTED",
                "Secret": "REDACTED",
                "private_key": "REDACTED",
                "cookie": "REDACTED",
                "set-cookie": "REDACTED",
                "x-auth-token": "REDACTED",
                "token_count": 3,
            }
        ],
    }
    assert [p["content"] for p in assistant["parts"]] == ["no", "next"]
    assert call["parts"][0]["id"] == result["parts"][0]["id"] == "a"
    assert custom["parts"][0]["id"] == output["parts"][0]["id"] == "b"
    assert output["parts"][0]["response"] == "done"


@pytest.mark.parametrize("mode", ["environment", "conversation", "turn"])
def test_decisions_metadata_only(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode != "conversation":
        monkeypatch.setenv(
            "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false"
        )
    with (
        _client(_ok) as client,
        Conversation(
            agent_name="test", include_content=mode != "conversation"
        ) as conversation,
    ):
        if mode == "turn":
            with conversation.start_turn():
                client.decisions.create(**_REQUEST)
        else:
            client.decisions.create(**_REQUEST)
    attrs = _chat(exporter)
    assert attrs["weave.integration.operation"] == "openai.decisions.create"
    assert attrs["gen_ai.usage.input_tokens"] == 159
    for span in exporter.get_finished_spans():
        assert set(span.attributes).isdisjoint(
            {
                "gen_ai.input.messages",
                "gen_ai.output.messages",
                "openai.decisions.questions",
                "gen_ai.system_instructions",
            }
        )


@pytest.mark.parametrize("extra", [0, 1])
def test_decisions_question_limit(exporter: InMemorySpanExporter, extra: int) -> None:
    questions = [
        {
            "type": "predicate",
            "instructions": "я"
            + "a"
            * (
                262144
                - len(json.dumps([{"type": "predicate", "instructions": "я"}]))
                + extra
            ),
        }
    ]
    with _client(_ok) as client:
        client.decisions.create(**{**_REQUEST, "questions": questions})
    attrs = _chat(exporter)
    if extra:
        assert "openai.decisions.questions" not in attrs
    else:
        assert json.loads(attrs["openai.decisions.questions"]) == questions


@pytest.mark.parametrize(
    "field",
    [
        "questions",
        "choices",
        "levels",
        "instructions",
        "input",
        "content",
        "image",
        "extra",
        "empty_string",
        "empty_mapping",
    ],
)
def test_decisions_preserves_inputs(exporter: InMemorySpanExporter, field: str) -> None:
    body = json.loads(json.dumps(_REQUEST))
    questions = body["questions"]
    if field == "questions":
        body["questions"] = iter(questions)
    elif field == "choices":
        questions[2]["choices"] = iter(questions[2]["choices"])
    elif field == "levels":
        questions.append(
            {
                "type": "score",
                "levels": iter([{"label": "ok"}]),
                "instructions": "Score",
            }
        )
    elif field == "extra":
        questions[0]["choices"] = [{"value": "secret"}]
    elif field == "empty_string":
        questions[2]["choices"] = ""
    elif field == "empty_mapping":
        questions.append({"type": "score", "instructions": "Score", "levels": {}})
    elif field in {"instructions", "image"}:
        questions[0]["instructions"] = (
            iter([{"type": "input_text", "text": "test"}])
            if field == "instructions"
            else [{"type": "input_image", "image_url": "secret"}]
        )
    else:
        parts = [{"type": "input_text", "text": "test"}]
        messages = [
            {"role": "user", "content": iter(parts) if field == "content" else parts}
        ]
        body["input"] = iter(messages) if field == "input" else messages
    sent = []

    def respond(request: Any) -> Any:
        sent.append(json.loads(request.content))
        return _ok(request)

    with _client(respond) as client:
        client.decisions.create(**body)
    attrs = _chat(exporter)
    if field in {"input", "content"}:
        assert sent[0]["input"][0]["content"][0]["text"] == "test"
        assert "gen_ai.input.messages" not in attrs
    else:
        assert "openai.decisions.questions" not in attrs
        if field in {"questions", "choices"}:
            assert sent[0]["questions"] == _REQUEST["questions"]
        elif field == "levels":
            assert sent[0]["questions"][-1]["levels"] == [{"label": "ok"}]
        elif field == "instructions":
            assert sent[0]["questions"][0]["instructions"] == [
                {"type": "input_text", "text": "test"}
            ]
    assert "secret" not in str(attrs)


@pytest.mark.parametrize(
    "outer",
    [
        "tool",
        "llm",
        "replacement",
        "implicit",
        "explicit",
        "wrapped",
        "copied",
        "body",
        "repr",
        "json",
        "json_utf8",
        "phrase",
        "later",
    ],
)
@pytest.mark.parametrize("capture", ["true", "false"])
def test_decisions_error(
    exporter: InMemorySpanExporter,
    outer: str,
    caplog: pytest.LogCaptureFixture,
    capture: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", capture)

    unrelated = (
        "separate limiter failed" if outer == "phrase" else "cache invalidation failed"
    )
    quoted = outer in {"repr", "json", "json_utf8"}

    def fail(request: Any) -> Any:
        detail = "invalid\nprivé" if quoted else "invalid"
        if outer in {"phrase", "later"}:
            detail = "rate limit"
        return httpx2.Response(400, json={"error": {"message": detail}})

    different = outer in {"replacement", "implicit", "explicit", "phrase"}
    replaced = different or quoted or outer in {"wrapped", "copied", "body", "later"}
    expected = RuntimeError if replaced else openai.BadRequestError

    def decide() -> None:
        with (
            _client(fail) as client,
            Conversation(agent_name="test") as conversation,
            conversation.start_turn() as turn,
        ):
            if outer == "llm":
                with turn.start_llm(model="external"):
                    client.decisions.create(**_REQUEST)
            elif replaced:
                try:
                    client.decisions.create(**_REQUEST)
                except openai.BadRequestError as exc:
                    if quoted or outer == "body":
                        message = exc.response.json()["error"]["message"]
                        if outer == "repr":
                            raise RuntimeError(f"decision failed: {message!r}") from exc
                        if quoted:
                            encoded = json.dumps(message, ensure_ascii=outer == "json")
                            raise RuntimeError(encoded) from exc
                        raise RuntimeError(f"request_{message}") from exc
                    if outer == "copied":
                        raise RuntimeError(str(exc)) from ValueError("primary")
                    if outer == "wrapped":
                        raise RuntimeError(exc) from exc
                    if outer == "later":
                        raise RuntimeError(
                            "separate limiter failed: rate limit"
                        ) from exc
                    if outer in {"explicit", "phrase"}:
                        raise RuntimeError(unrelated) from exc
                    if outer == "implicit":
                        raise RuntimeError(unrelated)  # noqa: B904
                    raise RuntimeError(unrelated) from None
            else:
                with (
                    turn.start_subagent(name="sub") as sub,
                    sub.start_tool(name="tool"),
                ):
                    client.decisions.create(**_REQUEST)

    with pytest.raises(expected):
        decide()
    assert "invalid" not in caplog.text
    spans = exporter.get_finished_spans()
    assert len(spans) == (2 if replaced else 3 if outer == "llm" else 4)
    for span in spans:
        assert span.status.status_code.name == "ERROR"
        assert not re.search(r"\b(invalid|rate limit)\b", span.to_json())
        if different and span is spans[-1]:
            assert span.status.description == unrelated
            assert "http.response.status_code" not in span.attributes
        else:
            assert not span.status.description
            assert not span.events
            assert span.attributes["http.response.status_code"] == 400


@pytest.mark.parametrize("wrapped", [False, True])
def test_decisions_task_group_error(
    wrapped: bool, exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.version_info < (3, 11):
        pytest.skip("TaskGroup requires Python 3.11")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false")

    async def fail(request: Any) -> Any:
        return httpx2.Response(400, json={"error": {"message": "sensitive input"}})

    async def run() -> None:
        async with openai.AsyncOpenAI(
            api_key="test",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fail)),
        ) as client:

            async def decide() -> None:
                try:
                    await client.decisions.create(**_REQUEST)
                except openai.BadRequestError as exc:
                    if wrapped:
                        raise RuntimeError(exc) from None
                    raise

            async with asyncio.TaskGroup() as group:
                group.create_task(decide())

    with (
        pytest.raises(builtins.ExceptionGroup) as caught,
        Conversation(agent_name="test") as conversation,
    ):
        with conversation.start_turn():
            asyncio.run(run())
    assert isinstance(
        caught.value.exceptions[0], RuntimeError if wrapped else openai.BadRequestError
    )
    chat, turn = exporter.get_finished_spans()
    assert turn.attributes["error.type"] == "ExceptionGroup"
    assert turn.attributes["http.response.status_code"] == 400
    assert turn.status.status_code.name == "ERROR"
    assert "sensitive input" not in turn.to_json()
    assert "sensitive input" not in chat.to_json()


def test_decisions_raw(exporter: InMemorySpanExporter) -> None:
    reads = []

    def chunks() -> Iterator[bytes]:
        reads.append("sync")
        yield json.dumps(_RESPONSE).encode()

    async def async_chunks() -> AsyncIterator[bytes]:
        reads.append("async")
        yield json.dumps(_RESPONSE).encode()

    def stream(request: Any) -> Any:
        return httpx2.Response(200, content=chunks())

    with _client(stream) as client:
        raw = client.decisions.with_raw_response.create(**_REQUEST)
        assert raw.parse().answers[2].choice is False
        with client.decisions.with_streaming_response.create(**_REQUEST) as response:
            assert reads == ["sync"]
            assert json.loads(response.read()) == _RESPONSE

    async def run() -> None:
        async def respond(request: Any) -> Any:
            return httpx2.Response(200, content=async_chunks())

        async with openai.AsyncOpenAI(
            api_key="test",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        ) as client:
            raw = await client.decisions.with_raw_response.create(**_REQUEST)
            assert raw.parse().answers[2].choice is False
            async with client.decisions.with_streaming_response.create(
                **_REQUEST
            ) as streamed:
                assert reads == ["sync", "sync", "async"]
                assert json.loads(await streamed.read()) == _RESPONSE

    asyncio.run(run())
    assert reads == ["sync", "sync", "async", "async"]
    spans = exporter.get_finished_spans()
    assert len(spans) == 8
    assert all("gen_ai.output.messages" not in span.attributes for span in spans)


def test_decisions_async_retry_and_cancellation(exporter: InMemorySpanExporter) -> None:
    async def run() -> None:
        attempts = 0

        async def respond(request: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx2.Response(
                    429,
                    headers={"retry-after-ms": "1"},
                    json={"error": {"message": "retry"}},
                )
            if json.loads(request.content)["input"] == "cancel":
                raise asyncio.CancelledError
            return _ok(request)

        async with openai.AsyncOpenAI(
            api_key="test",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        ) as client:
            with Conversation(agent_name="test"):
                result, cancelled = await asyncio.gather(
                    client.decisions.create(**_REQUEST),
                    client.decisions.create(**{**_REQUEST, "input": "cancel"}),
                    return_exceptions=True,
                )
            assert result.answers[2].choice is False
            assert isinstance(cancelled, asyncio.CancelledError)
            assert attempts == 3

    asyncio.run(run())
    spans = exporter.get_finished_spans()
    assert len(spans) == 4
    assert sorted(s.status.status_code.name for s in spans) == [
        "ERROR",
        "ERROR",
        "UNSET",
        "UNSET",
    ]
    assert len({s.context.trace_id for s in spans}) == 2


def test_decisions_ambient_parent_and_redaction(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    replacement = '"redacted"'
    anonymizer = Mock()
    anonymizer.anonymize.side_effect = lambda text, **_: SimpleNamespace(
        text=replacement
        if text == "José García"
        else text.replace("José García", "redacted")
    )
    monkeypatch.setattr(
        "weave.utils.pii_redaction._get_engines", lambda: (Mock(), anonymizer)
    )
    content = [{"type": "input_json", "data": {"name": "José García"}}]
    question = {"type": "predicate", "name": "José García", "instructions": "Urgent?"}
    answer = {"type": "predicate", "name": "José García", "probability": 0.9}

    def respond(request: Any) -> Any:
        return httpx2.Response(200, json={**_RESPONSE, "answers": [answer]})

    with (
        override_settings(redact_pii=True),
        otel_trace.get_tracer("test").start_as_current_span("parent"),
        _client(respond) as client,
    ):
        result = client.decisions.create(
            model=_REQUEST["model"],
            input=[{"role": "user", "content": content}],
            questions=[question],
        )
    assert result.answers[0].name == "José García"
    chat, parent = exporter.get_finished_spans()
    assert chat.parent.span_id == parent.context.span_id
    attrs = _chat(exporter)
    inputs = json.loads(attrs["gen_ai.input.messages"])[0]["parts"]
    assert json.loads(inputs[0]["content"]) == {"name": "redacted"}
    assert json.loads(attrs["openai.decisions.questions"]) == [
        {**question, "name": replacement}
    ]
    parts = json.loads(attrs["gen_ai.output.messages"])[0]["parts"]
    assert json.loads(parts[0]["content"]) == [{**answer, "name": replacement}]


@pytest.mark.parametrize(
    "invalid",
    [
        {"type": "choice", "choice": {"image_url": "secret"}},
        {"type": "refusal", "name": None, "choice": {"image_url": "secret"}},
    ],
)
def test_decisions_invalid_answer_omits_array(
    exporter: InMemorySpanExporter, invalid: dict[str, Any]
) -> None:
    answers = [*_RESPONSE["answers"], invalid]
    with _client(
        lambda _: httpx2.Response(200, json={**_RESPONSE, "answers": answers})
    ) as client:
        assert len(client.decisions.create(**_REQUEST).answers) == 4
    assert "gen_ai.output.messages" not in _chat(exporter)


@pytest.mark.parametrize("status", [200, 400])
def test_decisions_redaction_failure(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    def unavailable() -> None:
        raise ImportError("redaction unavailable")

    monkeypatch.setattr("weave.utils.pii_redaction._get_engines", unavailable)
    body = _RESPONSE if status == 200 else {"error": {"message": "sensitive input"}}
    parent = otel_trace.get_current_span()
    with (
        override_settings(redact_pii=True),
        _client(lambda _: httpx2.Response(status, json=body)) as client,
    ):
        if status == 200:
            assert client.decisions.create(**_REQUEST).answers[2].choice is False
        else:
            with pytest.raises(openai.BadRequestError, match="sensitive input"):
                client.decisions.create(**_REQUEST)
    assert otel_trace.get_current_span() is parent
    assert len(exporter.get_finished_spans()) == 2
    assert set(_chat(exporter)).isdisjoint(
        {
            "gen_ai.input.messages",
            "gen_ai.output.messages",
            "openai.decisions.questions",
        }
    )


def test_decisions_span_limit_after_redaction(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = TracerProvider(span_limits=SpanLimits(max_span_attribute_length=128))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel_trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setattr(
        "weave.utils.pii_redaction.redact_pii",
        lambda data: (
            {**data, "parts": [{"type": "text", "content": "x" * 129}]}
            if isinstance(data, dict)
            else data
        ),
    )
    try:
        with override_settings(redact_pii=True), _client(_ok) as client:
            client.decisions.create(**_REQUEST)
    finally:
        provider.shutdown()
    assert set(_chat(exporter)).isdisjoint(
        {
            "gen_ai.input.messages",
            "gen_ai.output.messages",
            "openai.decisions.questions",
        }
    )


def test_decisions_disabled(exporter: InMemorySpanExporter) -> None:
    with override_settings(disabled=True), _client(_ok) as client:
        assert client.decisions.create(**_REQUEST).answers[2].choice is False
    assert not exporter.get_finished_spans()

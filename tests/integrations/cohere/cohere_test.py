import os
from collections.abc import Generator

import cohere
import pytest

import weave
from weave.integrations.cohere.cohere_sdk import get_cohere_patcher
from weave.integrations.integration_utilities import op_name_from_ref

cohere_model = "command"  # You can change this to a specific model if needed


@pytest.fixture(autouse=True)
def patch_cohere() -> Generator[None, None, None]:
    """Patch Cohere for all tests in this file."""
    patcher = get_cohere_patcher()
    patcher.attempt_patch()
    yield
    patcher.undo_patch()


@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
def test_cohere(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")

    cohere_client = cohere.Client(api_key=api_key)

    response = cohere_client.chat(
        model=cohere_model,
        message="Hello, Cohere!",
        max_tokens=1024,
    )

    exp = response.text
    assert exp.strip() != ""
    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    # Integration-tracking metadata is stamped on every patched call.
    integration = call.attributes["integration"]
    assert integration["name"] == "cohere"
    assert integration["version"]  # weave SDK version
    assert integration["meta"]["package_name"] == "cohere"
    assert op_name_from_ref(call.op_name) == "cohere.Client.chat"
    output = call.output
    assert output.text == exp
    assert output.generation_id == response.generation_id
    assert output.citations == response.citations
    assert output.documents == response.documents
    assert output.is_search_required == response.is_search_required
    assert output.search_queries == response.search_queries
    assert output.search_results == response.search_results
    assert (
        output.meta.billed_units.input_tokens == response.meta.billed_units.input_tokens
    )
    assert (
        output.meta.billed_units.output_tokens
        == response.meta.billed_units.output_tokens
    )
    assert (
        output.meta.billed_units.search_units == response.meta.billed_units.search_units
    )
    assert (
        output.meta.billed_units.classifications
        == response.meta.billed_units.classifications
    )
    assert output.meta.tokens.input_tokens == response.meta.tokens.input_tokens
    assert output.meta.tokens.output_tokens == response.meta.tokens.output_tokens


@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
def test_cohere_stream(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")
    cohere_client = cohere.Client(api_key=api_key)

    stream = cohere_client.chat_stream(
        model=cohere_model,
        message="Hello, Cohere!",
        max_tokens=1024,
    )

    # they accumulate for us in the last message
    for event in stream:  # noqa: B007
        pass

    response = event.response  # the NonStreamedChatResponse
    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.Client.chat_stream"
    output = call.output
    assert output.text == response.text
    assert output.generation_id == response.generation_id
    summary = call.summary
    assert summary is not None
    assert output.generation_id == response.generation_id
    assert output.citations == response.citations
    assert output.documents == response.documents
    assert output.is_search_required == response.is_search_required
    assert output.search_queries == response.search_queries
    assert output.search_results == response.search_results
    assert (
        output.meta.billed_units.input_tokens == response.meta.billed_units.input_tokens
    )
    assert (
        output.meta.billed_units.output_tokens
        == response.meta.billed_units.output_tokens
    )
    assert (
        output.meta.billed_units.search_units == response.meta.billed_units.search_units
    )
    assert (
        output.meta.billed_units.classifications
        == response.meta.billed_units.classifications
    )
    assert output.meta.tokens.input_tokens == response.meta.tokens.input_tokens
    assert output.meta.tokens.output_tokens == response.meta.tokens.output_tokens


@pytest.mark.asyncio
@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
async def test_cohere_async(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")

    cohere_client = cohere.AsyncClient(api_key=api_key)

    response = await cohere_client.chat(
        model=cohere_model,
        message="Hello, Async Cohere!",
        max_tokens=1024,
    )

    exp = response.text
    assert exp.strip() != ""
    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.AsyncClient.chat"
    output = call.output
    assert output.text == exp
    assert output.generation_id == response.generation_id
    assert output.citations == response.citations
    assert output.documents == response.documents
    assert output.is_search_required == response.is_search_required
    assert output.search_queries == response.search_queries
    assert output.search_results == response.search_results
    assert (
        output.meta.billed_units.input_tokens == response.meta.billed_units.input_tokens
    )
    assert (
        output.meta.billed_units.output_tokens
        == response.meta.billed_units.output_tokens
    )
    assert (
        output.meta.billed_units.search_units == response.meta.billed_units.search_units
    )
    assert (
        output.meta.billed_units.classifications
        == response.meta.billed_units.classifications
    )
    assert output.meta.tokens.input_tokens == response.meta.tokens.input_tokens
    assert output.meta.tokens.output_tokens == response.meta.tokens.output_tokens


@pytest.mark.asyncio
@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
async def test_cohere_async_stream(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")
    cohere_client = cohere.AsyncClient(api_key=api_key)

    stream = cohere_client.chat_stream(
        model=cohere_model,
        message="Hello, Async Cohere Stream!",
        max_tokens=1024,
    )

    async for event in stream:  # noqa: B007
        pass

    response = event.response  # the NonStreamedChatResponse
    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.AsyncClient.chat_stream"
    output = call.output
    assert output.text == response.text
    assert output.generation_id == response.generation_id
    summary = call.summary
    assert summary is not None
    assert output.generation_id == response.generation_id
    assert output.citations == response.citations
    assert output.documents == response.documents
    assert output.is_search_required == response.is_search_required
    assert output.search_queries == response.search_queries
    assert output.search_results == response.search_results
    assert (
        output.meta.billed_units.input_tokens == response.meta.billed_units.input_tokens
    )
    assert (
        output.meta.billed_units.output_tokens
        == response.meta.billed_units.output_tokens
    )
    assert (
        output.meta.billed_units.search_units == response.meta.billed_units.search_units
    )
    assert (
        output.meta.billed_units.classifications
        == response.meta.billed_units.classifications
    )
    assert output.meta.tokens.input_tokens == response.meta.tokens.input_tokens
    assert output.meta.tokens.output_tokens == response.meta.tokens.output_tokens


@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
def test_cohere_v2(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")

    cohere_client = cohere.ClientV2(api_key=api_key)

    response = cohere_client.chat(
        model=cohere_model,
        messages=[{"role": "user", "content": "count to three"}],
        max_tokens=1024,
    )
    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.ClientV2.chat"
    output = call.output

    assert output.message.content[0].text == response.message.content[0].text
    assert output.id == response.id
    assert output.finish_reason == response.finish_reason
    assert output.message.role == response.message.role
    assert output.message.tool_calls == response.message.tool_calls
    assert output.message.tool_plan == response.message.tool_plan
    assert output.message.citations == response.message.citations

    assert (
        output.usage.billed_units.input_tokens
        == response.usage.billed_units.input_tokens
    )
    assert (
        output.usage.billed_units.output_tokens
        == response.usage.billed_units.output_tokens
    )
    assert output.usage.tokens.input_tokens == response.usage.tokens.input_tokens
    assert output.usage.tokens.output_tokens == response.usage.tokens.output_tokens


@pytest.mark.asyncio
@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
async def test_cohere_async_v2(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")

    cohere_client = cohere.AsyncClientV2(api_key=api_key)

    response = await cohere_client.chat(
        model=cohere_model,
        messages=[{"role": "user", "content": "count to three"}],
        max_tokens=1024,
    )
    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.AsyncClientV2.chat"
    output = call.output

    assert output.message.content[0].text == response.message.content[0].text
    assert output.id == response.id
    assert output.finish_reason == response.finish_reason
    assert output.message.role == response.message.role
    assert output.message.tool_calls == response.message.tool_calls
    assert output.message.tool_plan == response.message.tool_plan
    assert output.message.citations == response.message.citations

    assert (
        output.usage.billed_units.input_tokens
        == response.usage.billed_units.input_tokens
    )
    assert (
        output.usage.billed_units.output_tokens
        == response.usage.billed_units.output_tokens
    )
    assert output.usage.tokens.input_tokens == response.usage.tokens.input_tokens
    assert output.usage.tokens.output_tokens == response.usage.tokens.output_tokens


@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
def test_cohere_stream_v2(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")

    cohere_client = cohere.ClientV2(api_key=api_key)

    response = cohere_client.chat_stream(
        model=cohere_model,
        messages=[{"role": "user", "content": "count to three"}],
        max_tokens=10,
    )

    all_content = ""
    for event in response:
        if event is not None:
            if event.type == "message-start":
                id = event.id
                role = event.delta.message.role
            if event.type == "content-delta":
                all_content += event.delta.message.content.text
            if event.type == "message-end":
                finish_reason = event.delta.finish_reason

    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.ClientV2.chat_stream"
    output = call.output

    assert output.message.content[0].text == all_content
    assert output.id == id
    assert output.finish_reason == finish_reason
    assert output.message.role == role

    assert output.usage.billed_units.input_tokens == 3.0
    assert output.usage.billed_units.output_tokens == 9.0
    assert output.usage.tokens.input_tokens == 65.0
    assert output.usage.tokens.output_tokens == 10.0


@pytest.mark.asyncio
@pytest.mark.vcr(
    filter_headers=["authorization", "x-api-key"],
)
async def test_cohere_async_stream_v2(
    client: weave.trace.weave_client.WeaveClient,
) -> None:
    api_key = os.environ.get("COHERE_API_KEY", "DUMMY_API_KEY")

    cohere_client = cohere.AsyncClientV2(api_key=api_key)

    response = cohere_client.chat_stream(
        model=cohere_model,
        messages=[{"role": "user", "content": "count to three"}],
        max_tokens=15,
    )

    all_content = ""
    async for event in response:
        if event is not None:
            if event.type == "message-start":
                id = event.id
                role = event.delta.message.role
            if event.type == "content-delta":
                all_content += event.delta.message.content.text
            if event.type == "message-end":
                finish_reason = event.delta.finish_reason

    calls = list(client.get_calls())
    assert len(calls) == 1
    call = calls[0]

    assert call.exception is None
    assert call.ended_at is not None
    assert call.started_at < call.ended_at
    assert op_name_from_ref(call.op_name) == "cohere.AsyncClientV2.chat_stream"
    output = call.output

    assert output.message.content[0].text == all_content
    assert output.id == id
    assert output.finish_reason == finish_reason
    assert output.message.role == role

    assert output.usage.billed_units.input_tokens == 3.0
    assert output.usage.billed_units.output_tokens == 15.0
    assert output.usage.tokens.input_tokens == 65.0
    assert output.usage.tokens.output_tokens == 15.0


def test_cohere_accumulator_v2_keeps_tool_plan_and_calls() -> None:
    from functools import reduce

    from cohere.types import (
        ChatMessageEndEventDelta,
        ChatToolCallDeltaEventDelta,
        ChatToolCallDeltaEventDeltaMessage,
        ChatToolCallDeltaEventDeltaMessageToolCalls,
        ChatToolCallDeltaEventDeltaMessageToolCallsFunction,
        ChatToolCallStartEventDelta,
        ChatToolCallStartEventDeltaMessage,
        ChatToolPlanDeltaEventDelta,
        ChatToolPlanDeltaEventDeltaMessage,
        ToolCallV2,
        ToolCallV2Function,
    )
    from cohere.v2.types import (
        MessageEndV2ChatStreamResponse,
        ToolCallDeltaV2ChatStreamResponse,
        ToolCallEndV2ChatStreamResponse,
        ToolCallStartV2ChatStreamResponse,
        ToolPlanDeltaV2ChatStreamResponse,
    )

    from weave.integrations.cohere.cohere_sdk import cohere_accumulator_v2

    def plan(text: str) -> ToolPlanDeltaV2ChatStreamResponse:
        return ToolPlanDeltaV2ChatStreamResponse(
            delta=ChatToolPlanDeltaEventDelta(
                message=ChatToolPlanDeltaEventDeltaMessage(tool_plan=text)
            )
        )

    def start(index: int, name: str) -> ToolCallStartV2ChatStreamResponse:
        return ToolCallStartV2ChatStreamResponse(
            index=index,
            delta=ChatToolCallStartEventDelta(
                message=ChatToolCallStartEventDeltaMessage(
                    tool_calls=ToolCallV2(
                        id=f"call_{index}",
                        type="function",
                        function=ToolCallV2Function(name=name, arguments=""),
                    )
                )
            ),
        )

    def args(index: int, text: str) -> ToolCallDeltaV2ChatStreamResponse:
        return ToolCallDeltaV2ChatStreamResponse(
            index=index,
            delta=ChatToolCallDeltaEventDelta(
                message=ChatToolCallDeltaEventDeltaMessage(
                    tool_calls=ChatToolCallDeltaEventDeltaMessageToolCalls(
                        function=ChatToolCallDeltaEventDeltaMessageToolCallsFunction(
                            arguments=text
                        )
                    )
                )
            ),
        )

    events = [
        plan("I will look up "),
        plan("both cities."),
        start(0, "get_weather"),
        args(0, '{"city": '),
        args(0, '"Paris"}'),
        ToolCallEndV2ChatStreamResponse(index=0),
        start(1, "get_weather"),
        args(1, '{"city": "Rome"}'),
        ToolCallEndV2ChatStreamResponse(index=1),
        MessageEndV2ChatStreamResponse(
            delta=ChatMessageEndEventDelta(finish_reason="TOOL_CALL")
        ),
    ]
    acc = reduce(cohere_accumulator_v2, events, None)

    assert acc.message.tool_plan == "I will look up both cities."
    assert [
        (c.id, c.function.name, c.function.arguments) for c in acc.message.tool_calls
    ] == [
        ("call_0", "get_weather", '{"city": "Paris"}'),
        ("call_1", "get_weather", '{"city": "Rome"}'),
    ]
    assert acc.finish_reason == "TOOL_CALL"
    # The streamed start event must not be mutated by later argument deltas.
    assert events[2].delta.message.tool_calls.function.arguments == ""

from __future__ import annotations

import importlib
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from functools import partial, wraps
from typing import TYPE_CHECKING, Any, Generic, TypeVar
from urllib.parse import urlparse

import httpx
from openai import AsyncStream, Stream

# Do not import this module directly, it should only be invoked
from openai._legacy_response import LegacyAPIResponse
from openai._response import APIResponse, AsyncAPIResponse
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import (
    ChoiceDeltaFunctionCall,
    ChoiceDeltaToolCall,
    ChoiceDeltaToolCallFunction,
)
from openai.types.chat.chat_completion_message import FunctionCall
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function,
)

import weave
from weave.integrations.integration_metadata import (
    library_integration,
    with_integration_metadata,
)
from weave.integrations.openai_agents._otel_context import (
    has_active_sampled_model_span,
)
from weave.integrations.patcher import MultiPatcher, NoOpPatcher, SymbolPatcher
from weave.trace.autopatch import IntegrationSettings, OpSettings
from weave.trace.call import Call
from weave.trace.op import (
    _add_accumulator,
    _default_on_input_handler,
    _IteratorWrapper,
)
from weave.trace.op_accumulator import _Accumulator
from weave.trace.op_protocol import Op, ProcessedInputs
from weave.utils.stream_metrics import (
    WEAVE_STREAM_START_TIME,
    add_time_to_first_token_to_dict,
    calculate_time_to_first_token,
    init_stream_tracking,
    preserve_stream_attributes,
)

if TYPE_CHECKING:
    from openai.types.responses import Response, ResponseStreamEvent

_openai_patcher: MultiPatcher | None = None

OPENAI_INTEGRATION = library_integration("openai")
OPENAI_HOST = "api.openai.com"
SERVERLESS_INFERENCE_HOST = "api.inference.wandb.ai"
SERVERLESS_INFERENCE_LABEL = "Serverless Inference"
CHAT_COMPLETIONS_CREATE_OP = "openai.chat.completions.create"
CHAT_COMPLETIONS_PARSE_OP = "openai.chat.completions.parse"

logger = logging.getLogger(__name__)


def serverless_inference_call_display_name(
    default_display_name: str, call: Call
) -> str:
    """Label OpenAI-compatible W&B Inference calls by their requested model."""
    self_input = call.inputs.get("self")
    client = self_input.get("client") if isinstance(self_input, Mapping) else None
    base_url = client.get("base_url") if isinstance(client, Mapping) else None
    if (
        not isinstance(base_url, str)
        or urlparse(base_url).hostname != SERVERLESS_INFERENCE_HOST
    ):
        return default_display_name
    model = call.inputs.get("model")
    if isinstance(model, str) and model:
        return f"{SERVERLESS_INFERENCE_LABEL}: {model}"
    return SERVERLESS_INFERENCE_LABEL


def _parse_api_response(value: LegacyAPIResponse | APIResponse) -> Any:
    try:
        return value.parse()
    except httpx.ResponseNotRead:
        value.http_response.read()
        return value.parse()


def maybe_unwrap_api_response(value: Any) -> Any:
    """If the caller requests a raw response, we unwrap the APIResponse object.
    We take a very conservative approach to only unwrap the types we know about.
    """
    maybe_value: Any = None

    try:
        if isinstance(value, LegacyAPIResponse):
            maybe_value = _parse_api_response(value)

        if isinstance(value, APIResponse):
            maybe_value = _parse_api_response(value)
    except Exception:
        # This is best-effort unwrapping. If parsing still fails, fall back to the
        # original response so tracing does not alter the caller-visible behavior.
        return value

    if isinstance(maybe_value, (ChatCompletion, ChatCompletionChunk)):
        return maybe_value

    return value


RAW_RESPONSE_HEADER = "X-Stainless-Raw-Response"
_RawResponse = TypeVar("_RawResponse", APIResponse, AsyncAPIResponse)


def _is_streaming_raw_response(value: Any, inputs: dict) -> bool:
    """Whether `value` is the raw response `with_streaming_response` returns for a stream.

    `with_streaming_response.create(..., stream=True)` sends
    `X-Stainless-Raw-Response: stream` and returns an unparsed APIResponse. The
    caller gets the event stream from `parse()`, so that is where it is traced.
    """
    return (
        isinstance(value, (APIResponse, AsyncAPIResponse))
        and isinstance(inputs, dict)
        and bool(inputs.get("stream"))
        and value.http_response.request.headers.get(RAW_RESPONSE_HEADER) == "stream"
    )


class _TracedRawResponse(Generic[_RawResponse]):
    """An APIResponse from `with_streaming_response` whose parsed stream is traced.

    Everything except `parse()` and `close()` goes to the real response, so request
    ids, headers and the raw byte iterators are unchanged. The call finishes when
    the parsed stream ends, or when the response is closed, whichever comes first.
    """

    def __init__(
        self,
        response: _RawResponse,
        on_yield: Callable[[Any], None],
        on_finish: Callable[[BaseException | None], None],
    ) -> None:
        self._response = response
        self._on_yield = on_yield
        self._on_finish = on_finish
        self._traced_streams: set[int] = set()

    def __getattr__(self, name: str) -> Any:
        if name == "_response":
            raise AttributeError(name)
        return getattr(self._response, name)

    def _traced(self, stream: Any) -> Any:
        key = id(stream)
        if not isinstance(stream, (Stream, AsyncStream)) or key in self._traced_streams:
            return stream
        # Trace the SDK iterator so the stream keeps its type, iteration, and close methods.
        iterator = getattr(stream, "_iterator", None)
        if isinstance(iterator, (Iterator, AsyncIterator)):
            stream._iterator = _IteratorWrapper(
                iterator,
                self._on_yield,
                self._on_finish,
                partial(self._on_finish, None),
            )
            self._traced_streams.add(key)
        return stream


class _TracedStreamingResponse(_TracedRawResponse[APIResponse]):
    def parse(self, *, to: type | None = None) -> Any:
        if to is None:
            return self._traced(self._response.parse())
        return self._traced(self._response.parse(to=to))

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._on_finish(None)


class _TracedAsyncStreamingResponse(_TracedRawResponse[AsyncAPIResponse]):
    async def parse(self, *, to: type | None = None) -> Any:
        if to is None:
            return self._traced(await self._response.parse())
        return self._traced(await self._response.parse(to=to))

    async def close(self) -> None:
        try:
            await self._response.close()
        finally:
            self._on_finish(None)


def _add_openai_accumulator(
    op: Op,
    make_accumulator: Callable[[dict], Callable],
    *,
    should_accumulate: Callable[[dict], bool],
    on_finish_post_processor: Callable[[Any], Any],
) -> Op:
    """`_add_accumulator`, plus tracing for streams opened via `with_streaming_response`.

    Without this, the accumulator wraps the raw response itself. Nothing iterates
    that wrapper, so the call ends with no output, and the SDK's
    `await response.close()` gets the wrapper's synchronous `close()` and raises
    `TypeError` without closing the HTTP response.
    """
    op = _add_accumulator(
        op,
        make_accumulator,
        should_accumulate=should_accumulate,
        on_finish_post_processor=on_finish_post_processor,
    )
    accumulate = op._on_output_handler

    def on_output(value: Any, on_finish: Callable, inputs: dict) -> Any:
        if not _is_streaming_raw_response(value, inputs):
            return accumulate(value, on_finish, inputs)

        # Every parsed stream reads the same HTTP body and contributes to one call.
        accumulator = _Accumulator(make_accumulator(inputs))
        finished = False

        def finish(exception: BaseException | None) -> None:
            nonlocal finished
            if not finished:
                finished = True
                on_finish(accumulator.get_state(), exception)

        response_cls = (
            _TracedAsyncStreamingResponse
            if isinstance(value, AsyncAPIResponse)
            else _TracedStreamingResponse
        )
        return response_cls(value, accumulator.next, finish)

    op._on_output_handler = on_output
    return op


def openai_on_finish_post_processor(value: ChatCompletionChunk | None) -> dict | None:
    value = maybe_unwrap_api_response(value)

    def _get_function_call(
        function_call: ChoiceDeltaFunctionCall | None,
    ) -> FunctionCall | None:
        if function_call is None:
            return function_call
        if isinstance(function_call, ChoiceDeltaFunctionCall):
            return FunctionCall(
                arguments=function_call.arguments,
                name=function_call.name,
            )
        else:
            return None

    def _get_tool_calls(
        tool_calls: list[ChoiceDeltaToolCall] | None,
    ) -> list[ChatCompletionMessageToolCall] | None:
        if tool_calls is None:
            return tool_calls

        tool_calls_ = []
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                assert isinstance(tool_call, ChoiceDeltaToolCall)
                tool_calls_.append(
                    ChatCompletionMessageToolCall(
                        id=tool_call.id,
                        type=tool_call.type,
                        function=Function(
                            name=tool_call.function.name,
                            arguments=tool_call.function.arguments,
                        ),
                    )
                )
        return tool_calls_

    dump = None
    if isinstance(value, ChatCompletionChunk):
        dump = ChatCompletion(
            id=value.id,
            choices=[
                {
                    "index": choice.index,
                    "message": {
                        "content": choice.delta.content,
                        "role": choice.delta.role,
                        "function_call": _get_function_call(choice.delta.function_call),
                        "tool_calls": _get_tool_calls(choice.delta.tool_calls),
                    },
                    "logprobs": choice.logprobs,
                    "finish_reason": choice.finish_reason,
                }
                for choice in value.choices
            ],
            created=value.created,
            model=value.model,
            object="chat.completion",
            system_fingerprint=value.system_fingerprint,
            usage=value.usage if hasattr(value, "usage") else None,
        ).model_dump(exclude_unset=True, exclude_none=True)
    elif not hasattr(value, "model_dump"):
        return value
    else:
        dump = value.model_dump(exclude_unset=True, exclude_none=True)
    if hasattr(value, "_request_id"):
        dump["request_id"] = value._request_id

    # Add time to first token if available
    dump = add_time_to_first_token_to_dict(dump, value)

    return dump


def _openai_chunk_has_content(chunk: ChatCompletionChunk) -> bool:
    """Detect if an OpenAI chunk contains actual content (first token).

    Args:
        chunk: The OpenAI ChatCompletionChunk to check.

    Returns:
        True if the chunk contains content, False otherwise.
    """
    for choice in chunk.choices:
        if choice.delta and choice.delta.content:
            return True
    return False


def openai_accumulator(
    acc: ChatCompletionChunk | None,
    value: ChatCompletionChunk,
    skip_last: bool = False,
    stream_start_time: float | None = None,
) -> ChatCompletionChunk:
    def _process_chunk(
        chunk: ChatCompletionChunk, acc_choices: list[dict] | None = None
    ) -> list[dict]:
        """Once the first_chunk is set (acc), take the next chunk and append the message content
        to the message content of acc or first_chunk.
        """
        if acc_choices is None:
            acc_choices = []

        for chunk_choice in chunk.choices:
            for _i in range(chunk_choice.index + 1 - len(acc_choices)):
                acc_choices.append(
                    {
                        "index": len(acc_choices),
                        "delta": {
                            "content": None,
                            "function_call": None,
                            "tool_calls": None,
                        },
                        "logprobs": None,
                        "finish_reason": None,
                    }
                )
            # choice fields
            choice = acc_choices[chunk_choice.index]
            if chunk_choice.finish_reason:
                choice["finish_reason"] = chunk_choice.finish_reason
            if chunk_choice.logprobs:
                choice["logprobs"] = chunk_choice.logprobs

            # See https://github.com/openai/openai-python/issues/1677
            # Per the OpenAI SDK, delta is not Optional. However, the AzureOpenAI service
            # will return a None delta under some conditions, including when you have enabled
            # custom content filtering settings with the Asynchronous_filter streaming setting.
            if chunk_choice.delta is None:
                continue

            # message
            if chunk_choice.delta.content:
                if choice["delta"]["content"] is None:
                    choice["delta"]["content"] = ""
                choice["delta"]["content"] += chunk_choice.delta.content  # type: ignore
            if chunk_choice.delta.role:
                choice["delta"]["role"] = chunk_choice.delta.role

            # function calling
            if chunk_choice.delta.function_call:
                if choice["delta"]["function_call"] is None:
                    choice["delta"]["function_call"] = ChoiceDeltaFunctionCall(
                        arguments=chunk_choice.delta.function_call.arguments,
                        name=chunk_choice.delta.function_call.name,
                    )
                else:
                    choice["delta"]["function_call"]["arguments"] += (
                        chunk_choice.delta.function_call.arguments
                    )

            # tool calls
            if chunk_choice.delta.tool_calls:
                if choice["delta"]["tool_calls"] is None:
                    choice["delta"]["tool_calls"] = []
                    tool_call_delta = chunk_choice.delta.tool_calls[
                        0
                    ]  # when streaming, we get one
                    choice["delta"]["tool_calls"].append(  # type: ignore
                        ChoiceDeltaToolCall(
                            id=tool_call_delta.id,
                            index=tool_call_delta.index,
                            function=ChoiceDeltaToolCallFunction(
                                name=tool_call_delta.function.name,  # type: ignore
                                arguments="",
                            ),
                            type=tool_call_delta.type,
                        )
                    )
                else:
                    tool_call_delta = chunk_choice.delta.tool_calls[0]
                    if tool_call_delta.index > len(choice["delta"]["tool_calls"]) - 1:
                        choice["delta"]["tool_calls"].append(
                            ChoiceDeltaToolCall(
                                index=tool_call_delta.index,
                                function=ChoiceDeltaToolCallFunction(
                                    name=None,
                                    arguments="",
                                ),
                            ).model_dump()
                        )
                    tool_call = choice["delta"]["tool_calls"][tool_call_delta.index]
                    if tool_call_delta.id is not None:
                        tool_call["id"] = tool_call_delta.id
                    if tool_call_delta.type is not None:
                        tool_call["type"] = tool_call_delta.type
                    if tool_call_delta.function is not None:
                        if tool_call_delta.function.name is not None:
                            tool_call["function"]["name"] = (
                                tool_call_delta.function.name
                            )
                        if tool_call_delta.function.arguments is not None:
                            tool_call["function"]["arguments"] += (
                                tool_call_delta.function.arguments
                            )

        return acc_choices

    if acc is None:
        if hasattr(value, "choices"):
            output_choices = _process_chunk(value)
            acc = ChatCompletionChunk(
                id=value.id,  # Each chunk has the same ID
                choices=output_choices,
                created=value.created,  # Each chunk has the same timestamp
                model=value.model,
                # The AzureOpenAI service will return an initial chunk with object=''
                # which causes a pydantic_core._pydantic_core.ValidationError as
                # the OpenAI SDK requires this literal value.
                object=value.object or "chat.completion.chunk",
                system_fingerprint=value.system_fingerprint,
            )
            # Initialize stream tracking with pre-stored start time
            init_stream_tracking(acc, stream_start_time)
            return acc
        else:
            raise ValueError("Initial event must contain choices")

    output_choices = _process_chunk(
        value, [choice.model_dump() for choice in acc.choices]
    )

    # Calculate time to first token if this is the first chunk with content
    calculate_time_to_first_token(acc, value, _openai_chunk_has_content)

    # Create new accumulator and preserve stream attributes
    old_acc = acc
    acc = ChatCompletionChunk(
        id=acc.id,
        choices=output_choices,
        created=acc.created,
        model=acc.model,
        object=acc.object,
        system_fingerprint=acc.system_fingerprint,
    )

    # Preserve stream tracking attributes
    preserve_stream_attributes(old_acc, acc)

    # add usage info
    if len(value.choices) == 0 and value.usage:
        acc.usage = value.usage
        if skip_last:
            raise StopIteration(acc)

    return acc


# Unlike other integrations, streaming is based on input flag
def should_use_accumulator(inputs: dict) -> bool:
    return (
        isinstance(inputs, dict)
        and bool(inputs.get("stream"))
        # This is very critical. When `"X-Stainless-Raw-Response` is true, the response
        # is an APIResponse object. This is very hard to mock/patch for the streaming use
        # case, so we don't even try.
        and not inputs.get("extra_headers", {}).get("X-Stainless-Raw-Response")
        == "true"
    )


def convert_completion_to_dict(obj: Any) -> dict:
    return {
        "client": {
            "base_url": str(obj._client._base_url),
            "version": obj._client._version,
        },
    }


def completion_instance_check(obj: Any) -> bool:
    return (
        hasattr(obj, "messages")
        and hasattr(obj, "_client")
        and hasattr(obj._client, "_base_url")
        and hasattr(obj._client, "_version")
    )


def openai_on_input_handler(
    func: Op, args: tuple, kwargs: dict
) -> ProcessedInputs | None:
    original_args = args
    original_kwargs = kwargs

    processed_inputs = _default_on_input_handler(func, tuple(args), kwargs)
    inputs = processed_inputs.inputs

    # Capture start time for streaming requests
    if kwargs.get("stream"):
        inputs[WEAVE_STREAM_START_TIME] = time.time()

    args = list(args)  # type: ignore[assignment]
    if len(args) > 0 and completion_instance_check(args[0]):
        # This will be the `self` argument to the function, convert it to a dict
        args[0] = convert_completion_to_dict(args[0])  # type: ignore[index]
        inputs.update({"self": args[0]})

    if len(args) == 2 and isinstance(args[1], weave.EasyPrompt):
        original_args = args
        original_kwargs = kwargs
        prompt = args[1]
        args = args[:-1]
        kwargs.update(prompt.as_dict())
        inputs.update(
            {
                "prompt": prompt,
            }
        )

    return ProcessedInputs(
        original_args=original_args,
        original_kwargs=original_kwargs,
        args=tuple(args),
        kwargs=kwargs,
        inputs=inputs,
    )


def _normalize_openai_cache_tokens(usage: dict[str, Any]) -> None:
    """Copy OpenAI's nested cache token fields to Weave usage fields.

    Chat Completions nests cache reads and writes under prompt_tokens_details,
    and Responses nests them under input_tokens_details. This copies them to
    `cache_read_input_tokens` and `cache_creation_input_tokens`.
    """
    for details_key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(details_key)
        if not isinstance(details, dict):
            continue
        for source_key, target_key in (
            ("cached_tokens", "cache_read_input_tokens"),
            ("cache_write_tokens", "cache_creation_input_tokens"),
        ):
            value = details.get(source_key)
            if value is not None:
                usage.setdefault(target_key, value)


def openai_on_finish(
    call: Any, output: Any, exception: BaseException | None = None
) -> None:
    """Normalize cache token fields in the usage summary."""
    if call.summary is None:
        return
    usage_map = call.summary.get("usage")
    if not isinstance(usage_map, dict):
        return
    for model_usage in usage_map.values():
        if isinstance(model_usage, dict):
            _normalize_openai_cache_tokens(model_usage)


def create_wrapper_sync(settings: OpSettings) -> Callable[[Callable], Callable]:
    def wrapper(fn: Callable) -> Callable:
        """We need to do this so we can check if `stream` is used."""

        def _add_stream_options(fn: Callable) -> Callable:
            @wraps(fn)
            def _wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
                if kwargs.get("stream") and kwargs.get("stream_options") is None:
                    completion = self
                    base_url = str(completion._client._base_url)
                    # Only set stream_options if it targets the OpenAI endpoints
                    if urlparse(base_url).hostname == OPENAI_HOST:
                        kwargs["stream_options"] = {"include_usage": True}

                return fn(self, *args, **kwargs)

            return _wrapper

        def _openai_stream_options_is_set(inputs: dict) -> bool:
            if inputs.get("stream_options") is not None:
                return True
            return False

        op_kwargs = settings.model_dump()
        op = weave.op(_add_stream_options(fn), **op_kwargs)

        op._set_on_input_handler(openai_on_input_handler)
        op._set_on_finish_handler(openai_on_finish)
        return _add_openai_accumulator(
            op,  # type: ignore
            make_accumulator=lambda inputs: (
                lambda acc, value: openai_accumulator(
                    acc,
                    value,
                    skip_last=not _openai_stream_options_is_set(inputs),
                    stream_start_time=inputs.get(WEAVE_STREAM_START_TIME),
                )
            ),
            should_accumulate=should_use_accumulator,
            on_finish_post_processor=openai_on_finish_post_processor,
        )

    return wrapper


# Surprisingly, the async `client.chat.completions.create` does not pass
# `inspect.iscoroutinefunction`, so we can't dispatch on it and must write
# it manually here...
def create_wrapper_async(
    settings: OpSettings, *, bypass_for_agents_model_span: bool = False
) -> Callable[[Callable], Callable]:
    def wrapper(fn: Callable) -> Callable:
        """We need to do this so we can check if `stream` is used."""

        def _add_stream_options(fn: Callable) -> Callable:
            @wraps(fn)
            async def _wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
                if kwargs.get("stream") and kwargs.get("stream_options") is None:
                    completion = self
                    base_url = str(completion._client._base_url)
                    # Only set stream_options if it targets the OpenAI endpoints
                    if urlparse(base_url).hostname == OPENAI_HOST:
                        kwargs["stream_options"] = {"include_usage": True}

                return await fn(self, *args, **kwargs)

            return _wrapper

        def _openai_stream_options_is_set(inputs: dict) -> bool:
            if inputs.get("stream_options") is not None:
                return True
            return False

        op_kwargs = settings.model_dump()
        op = weave.op(_add_stream_options(fn), **op_kwargs)
        op._set_on_input_handler(openai_on_input_handler)
        op._set_on_finish_handler(openai_on_finish)
        traced = _add_openai_accumulator(
            op,  # type: ignore
            make_accumulator=lambda inputs: (
                lambda acc, value: openai_accumulator(
                    acc,
                    value,
                    skip_last=not _openai_stream_options_is_set(inputs),
                    stream_start_time=inputs.get(WEAVE_STREAM_START_TIME),
                )
            ),
            should_accumulate=should_use_accumulator,
            on_finish_post_processor=openai_on_finish_post_processor,
        )
        if not bypass_for_agents_model_span:
            return traced

        @wraps(fn)
        async def _dispatch(self: Any, *args: Any, **kwargs: Any) -> Any:
            if has_active_sampled_model_span():
                return await fn(self, *args, **kwargs)
            return await traced(self, *args, **kwargs)

        return _dispatch

    return wrapper


def _pad_output(acc: Response, value: ResponseStreamEvent) -> Response:
    if len(acc.output) <= value.output_index:
        missing_len = value.output_index - len(acc.output) + 1
        acc.output.extend([""] * missing_len)
    return acc


### Responses API
def responses_accumulator(acc: Response | None, value: ResponseStreamEvent) -> Response:
    from openai.types.responses import (
        Response,
        ResponseAudioDeltaEvent,
        ResponseAudioDoneEvent,
        ResponseAudioTranscriptDeltaEvent,
        ResponseAudioTranscriptDoneEvent,
        ResponseCodeInterpreterCallCodeDeltaEvent,
        ResponseCodeInterpreterCallCodeDoneEvent,
        ResponseCodeInterpreterCallCompletedEvent,
        ResponseCodeInterpreterCallInProgressEvent,
        ResponseCodeInterpreterCallInterpretingEvent,
        ResponseCompletedEvent,
        ResponseContentPartAddedEvent,
        ResponseContentPartDoneEvent,
        ResponseCreatedEvent,
        ResponseErrorEvent,
        ResponseFailedEvent,
        ResponseFileSearchCallCompletedEvent,
        ResponseFileSearchCallInProgressEvent,
        ResponseFileSearchCallSearchingEvent,
        ResponseFunctionCallArgumentsDeltaEvent,
        ResponseFunctionCallArgumentsDoneEvent,
        ResponseIncompleteEvent,
        ResponseInProgressEvent,
        ResponseOutputItemAddedEvent,
        ResponseOutputItemDoneEvent,
        ResponseRefusalDeltaEvent,
        ResponseRefusalDoneEvent,
        ResponseTextDeltaEvent,
        ResponseTextDoneEvent,
        ResponseWebSearchCallCompletedEvent,
        ResponseWebSearchCallInProgressEvent,
        ResponseWebSearchCallSearchingEvent,
    )

    # ResponseOutputTextAnnotationAddedEvent was introduced in openai 1.80.0
    is_new_sdk = False
    try:
        from openai.types.responses import ResponseOutputTextAnnotationAddedEvent

        is_new_sdk = True
    except ImportError:
        pass

    if acc is None:
        acc = Response(
            id="",
            created_at=0,
            model="",
            object="response",
            output=[],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
        )

    # 1. "Response" object events, either at the start or end of a slice of the stream
    if isinstance(
        value,
        (
            ResponseCreatedEvent,
            ResponseInProgressEvent,
            ResponseIncompleteEvent,
            ResponseCompletedEvent,
            ResponseFailedEvent,
        ),
    ):
        # In the happy path, the final event is ResponseCompletedEvent with a fully
        # populated response object.  This is the most faithful representation, so
        # just use this if available.

        # As an MVP this alone is probably sufficient for the streaming case (assuming
        # the user does not close the stream mid-response).
        acc = value.response

    # 2. "Delta" events, which are streamed parts appended to an InProgressEvent
    # 2a. Events with an output_index
    elif isinstance(
        value,
        (
            ResponseCodeInterpreterCallCodeDeltaEvent,
            ResponseFunctionCallArgumentsDeltaEvent,
            ResponseRefusalDeltaEvent,
            ResponseTextDeltaEvent,
        ),
    ):
        acc = _pad_output(acc, value)

        acc.output[value.output_index] += value.delta

    # 2b. Events without an output_index
    elif isinstance(
        value,
        (
            ResponseAudioDeltaEvent,
            ResponseAudioTranscriptDeltaEvent,
        ),
    ):
        # Not obvious how to handle these since there is no output_index
        if not acc.output:
            acc.output = [""]

        if value.delta is None:
            # This is likely the case where not all event types are available in the SDK (ResponseOutputTextAnnotationAddedEvent)
            logger.warning(
                "Some responses could not be processed with your current version of the OpenAI SDK. Please upgrade to the latest version."
            )
        else:
            acc.output[0] += value.delta

    elif is_new_sdk:
        if isinstance(value, ResponseOutputTextAnnotationAddedEvent):
            # Not obvious how to handle this since there is no delta
            ...

    # Everything else
    elif isinstance(
        value,
        (
            ResponseContentPartAddedEvent,
            ResponseErrorEvent,
            ResponseOutputItemAddedEvent,
        ),
    ):
        ...

    # 3. No-op events: these are not needed for the accumulator
    # 3a. "Done" events
    elif isinstance(
        value,
        (
            ResponseAudioDoneEvent,
            ResponseAudioTranscriptDoneEvent,
            ResponseCodeInterpreterCallCodeDoneEvent,
            ResponseContentPartDoneEvent,
            ResponseFunctionCallArgumentsDoneEvent,
            ResponseOutputItemDoneEvent,
            ResponseRefusalDoneEvent,
            ResponseTextDoneEvent,
        ),
    ):
        pass  # Nothing to do here

    # 3b. "Tool Completed" events
    elif isinstance(
        value,
        (
            ResponseCodeInterpreterCallCompletedEvent,
            ResponseFileSearchCallCompletedEvent,
            ResponseWebSearchCallCompletedEvent,
        ),
    ):
        pass  # Nothing to do here

    # 3c. "Tool In Progress" events
    elif isinstance(
        value,
        (
            ResponseCodeInterpreterCallInProgressEvent,
            ResponseFileSearchCallInProgressEvent,
            ResponseWebSearchCallInProgressEvent,
        ),
    ):
        pass  # Nothing to do here

    # 3d. "Tool Action" events
    elif isinstance(
        value,
        (
            ResponseCodeInterpreterCallInterpretingEvent,
            ResponseFileSearchCallSearchingEvent,
            ResponseWebSearchCallSearchingEvent,
        ),
    ):
        pass  # Nothing to do here

    return acc


def should_use_responses_accumulator(inputs: dict) -> bool:
    return isinstance(inputs, dict) and inputs.get("stream") is True


def responses_on_finish_post_processor(value: Response | None) -> dict | None:
    if value is None:
        return None

    dump = value.model_dump(exclude_unset=True, exclude_none=True)

    # Extract request_id if available (similar to completions API)
    if hasattr(value, "_request_id"):
        dump["request_id"] = value._request_id

    return dump


def create_wrapper_responses_sync(
    settings: OpSettings,
) -> Callable[[Callable], Callable]:
    def wrapper(fn: Callable) -> Callable:
        op_kwargs = settings.model_dump()

        @wraps(fn)
        def _inner(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        op = weave.op(_inner, **op_kwargs)
        op._set_on_input_handler(openai_on_input_handler)
        op._set_on_finish_handler(openai_on_finish)
        return _add_openai_accumulator(
            op,  # type: ignore
            make_accumulator=lambda inputs: responses_accumulator,
            should_accumulate=should_use_responses_accumulator,
            on_finish_post_processor=responses_on_finish_post_processor,
        )

    return wrapper


def create_wrapper_responses_async(
    settings: OpSettings, *, bypass_for_agents_model_span: bool = False
) -> Callable[[Callable], Callable]:
    def wrapper(fn: Callable) -> Callable:
        op_kwargs = settings.model_dump()

        @wraps(fn)
        async def _inner(*args: Any, **kwargs: Any) -> Any:
            return await fn(*args, **kwargs)

        op = weave.op(_inner, **op_kwargs)
        op._set_on_input_handler(openai_on_input_handler)
        op._set_on_finish_handler(openai_on_finish)
        traced = _add_openai_accumulator(
            op,  # type: ignore
            make_accumulator=lambda inputs: responses_accumulator,
            should_accumulate=should_use_responses_accumulator,
            on_finish_post_processor=responses_on_finish_post_processor,
        )
        if not bypass_for_agents_model_span:
            return traced

        @wraps(fn)
        async def _dispatch(*args: Any, **kwargs: Any) -> Any:
            if has_active_sampled_model_span():
                return await fn(*args, **kwargs)
            return await traced(*args, **kwargs)

        return _dispatch

    return wrapper


def get_openai_patcher(
    settings: IntegrationSettings | None = None,
) -> MultiPatcher | NoOpPatcher:
    if settings is None:
        settings = IntegrationSettings()

    if not settings.enabled:
        return NoOpPatcher()

    global _openai_patcher  # noqa: PLW0603
    if _openai_patcher is not None:
        return _openai_patcher

    base = with_integration_metadata(settings.op_settings, OPENAI_INTEGRATION)
    completions_create_name = base.name or CHAT_COMPLETIONS_CREATE_OP
    completions_parse_name = base.name or CHAT_COMPLETIONS_PARSE_OP
    # Only label by serverless model when the user hasn't set their own name/display.
    completions_create_display_name = base.call_display_name
    completions_parse_display_name = base.call_display_name
    if base.name is None and base.call_display_name is None:
        completions_create_display_name = partial(
            serverless_inference_call_display_name, completions_create_name
        )
        completions_parse_display_name = partial(
            serverless_inference_call_display_name, completions_parse_name
        )

    completions_create_settings = base.model_copy(
        update={
            "name": completions_create_name,
            "call_display_name": completions_create_display_name,
            "kind": base.kind or "llm",
        }
    )
    async_completions_create_settings = base.model_copy(
        update={
            "name": completions_create_name,
            "call_display_name": completions_create_display_name,
            "kind": base.kind or "llm",
        }
    )
    completions_parse_settings = base.model_copy(
        update={
            "name": completions_parse_name,
            "call_display_name": completions_parse_display_name,
            "kind": base.kind or "llm",
        }
    )
    async_completions_parse_settings = base.model_copy(
        update={
            "name": completions_parse_name,
            "call_display_name": completions_parse_display_name,
            "kind": base.kind or "llm",
        }
    )
    moderation_create_settings = base.model_copy(
        update={"name": base.name or "openai.moderations.create"}
    )
    async_moderation_create_settings = base.model_copy(
        update={"name": base.name or "openai.moderations.create"}
    )
    embeddings_create_settings = base.model_copy(
        update={
            "name": base.name or "openai.embeddings.create",
            "kind": base.kind or "llm",
        }
    )
    async_embeddings_create_settings = base.model_copy(
        update={
            "name": base.name or "openai.embeddings.create",
            "kind": base.kind or "llm",
        }
    )
    responses_create_settings = base.model_copy(
        update={
            "name": base.name or "openai.responses.create",
            "kind": base.kind or "llm",
        }
    )
    async_responses_create_settings = base.model_copy(
        update={
            "name": base.name or "openai.responses.create",
            "kind": base.kind or "llm",
        }
    )
    responses_parse_settings = base.model_copy(
        update={
            "name": base.name or "openai.responses.parse",
            "kind": base.kind or "llm",
        }
    )
    async_responses_parse_settings = base.model_copy(
        update={
            "name": base.name or "openai.responses.parse",
            "kind": base.kind or "llm",
        }
    )

    _openai_patcher = MultiPatcher(
        [
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.chat.completions"),
                "Completions.create",
                create_wrapper_sync(settings=completions_create_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.chat.completions"),
                "AsyncCompletions.create",
                create_wrapper_async(
                    settings=async_completions_create_settings,
                    bypass_for_agents_model_span=True,
                ),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.chat.completions"),
                "Completions.parse",
                create_wrapper_sync(settings=completions_parse_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.chat.completions"),
                "AsyncCompletions.parse",
                create_wrapper_async(settings=async_completions_parse_settings),
            ),
            # Beta methods were removed in 1.92.0
            SymbolPatcher(
                lambda: importlib.import_module(
                    "openai.resources.beta.chat.completions"
                ),
                "Completions.parse",
                create_wrapper_sync(settings=completions_parse_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module(
                    "openai.resources.beta.chat.completions"
                ),
                "AsyncCompletions.parse",
                create_wrapper_async(settings=async_completions_parse_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.moderations"),
                "Moderations.create",
                create_wrapper_sync(settings=moderation_create_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.moderations"),
                "AsyncModerations.create",
                create_wrapper_async(settings=async_moderation_create_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.embeddings"),
                "Embeddings.create",
                create_wrapper_sync(settings=embeddings_create_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.embeddings"),
                "AsyncEmbeddings.create",
                create_wrapper_async(settings=async_embeddings_create_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.responses"),
                "Responses.create",
                create_wrapper_responses_sync(settings=responses_create_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.responses"),
                "AsyncResponses.create",
                create_wrapper_responses_async(
                    settings=async_responses_create_settings,
                    bypass_for_agents_model_span=True,
                ),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.responses"),
                "Responses.parse",
                create_wrapper_responses_sync(settings=responses_parse_settings),
            ),
            SymbolPatcher(
                lambda: importlib.import_module("openai.resources.responses"),
                "AsyncResponses.parse",
                create_wrapper_responses_async(settings=async_responses_parse_settings),
            ),
        ]
    )

    return _openai_patcher

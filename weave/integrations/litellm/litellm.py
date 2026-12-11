from __future__ import annotations

import importlib
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

import weave
from weave.integrations.integration_metadata import (
    library_integration,
    with_integration_metadata,
)
from weave.integrations.integration_utilities import should_use_accumulator
from weave.integrations.openai.usage import openai_on_finish
from weave.integrations.patcher import MultiPatcher, NoOpPatcher, SymbolPatcher
from weave.trace.autopatch import IntegrationSettings, OpSettings
from weave.trace.op import _add_accumulator

if TYPE_CHECKING:
    from litellm.types.llms.openai import ResponsesAPIStreamingResponse
    from litellm.utils import ModelResponse

_litellm_patcher: MultiPatcher | None = None

LITELLM_INTEGRATION = library_integration("litellm")


# This accumulator is nearly identical to the mistral accumulator, just with different types.
def litellm_accumulator(
    acc: ModelResponse | None,
    value: ModelResponse,
) -> ModelResponse:
    # This import should be safe at this point
    from litellm.utils import Choices, Message, ModelResponse, Usage

    if acc is None:
        acc = ModelResponse(
            id=value.id,
            object=value.object,
            created=value.created,
            model=value.model,
            choices=[],
            usage=Usage(prompt_tokens=0, total_tokens=0, completion_tokens=None),
        )

    # Merge in the usage info
    if "usage" in value.model_fields_set and value.usage is not None:
        acc.usage.prompt_tokens += value.usage.prompt_tokens
        acc.usage.total_tokens += value.usage.total_tokens
        if acc.usage.completion_tokens is None:
            acc.usage.completion_tokens = value.usage.completion_tokens
        else:
            acc.usage.completion_tokens += value.usage.completion_tokens
        # Pass through cache token fields if present
        if value.usage.cache_read_input_tokens is not None:
            acc.usage.cache_read_input_tokens = (
                acc.usage.cache_read_input_tokens or 0
            ) + value.usage.cache_read_input_tokens
        if value.usage.cache_creation_input_tokens is not None:
            acc.usage.cache_creation_input_tokens = (
                acc.usage.cache_creation_input_tokens or 0
            ) + value.usage.cache_creation_input_tokens

    # Loop through the choices and add their deltas
    for delta_choice in value.choices:
        while delta_choice.index >= len(acc.choices):
            acc.choices.append(
                Choices(
                    index=len(acc.choices),
                    message=Message(role="", content=""),
                    finish_reason=None,
                )
            )
        acc.choices[delta_choice.index].message.role = (
            delta_choice.delta.role or acc.choices[delta_choice.index].message.role
        )
        acc.choices[delta_choice.index].message.content += (
            delta_choice.delta.content or ""
        )
        if delta_choice.delta.tool_calls:
            if acc.choices[delta_choice.index].message.tool_calls is None:
                acc.choices[delta_choice.index].message.tool_calls = []
            acc.choices[
                delta_choice.index
            ].message.tool_calls += delta_choice.delta.tool_calls
        acc.choices[delta_choice.index].finish_reason = (
            delta_choice.finish_reason or acc.choices[delta_choice.index].finish_reason
        )

    return acc


def litellm_responses_accumulator(
    acc: dict[str, Any] | None, event: ResponsesAPIStreamingResponse
) -> dict[str, Any] | None:
    data = event.model_dump(exclude_none=True)
    kind = data["type"]
    if "response" in data:
        snapshot = data["response"]
        if kind == "response.in_progress" and acc and not snapshot.get("output"):
            snapshot["output"] = acc["output"]
        return snapshot

    if "output_index" not in data:
        return acc
    if acc is None:
        acc = {"output": []}
    output = acc["output"]
    index = data["output_index"]
    if index > len(output):
        return acc
    if kind in {"response.output_item.added", "response.output_item.done"}:
        if "item" in data:
            output[index : index + 1] = [data["item"]]
    elif kind in {
        "response.output_text.delta",
        "response.output_text.done",
        "response.refusal.delta",
        "response.refusal.done",
        "response.content_part.added",
        "response.content_part.done",
    }:
        if index == len(output):
            output.append(
                {
                    "type": "message",
                    "id": data["item_id"],
                    "role": "assistant",
                    "content": [],
                }
            )
        parts = output[index]["content"]
        part_index = data["content_index"]
        if part_index > len(parts):
            return acc
        if "part" in data:
            parts[part_index : part_index + 1] = [data["part"]]
        else:
            field = "refusal" if kind.startswith("response.refusal.") else "text"
            if part_index == len(parts):
                parts.append(
                    {
                        "type": "refusal" if field == "refusal" else "output_text",
                        field: "",
                    }
                )
            part = parts[part_index]
            if "delta" in data:
                part[field] += data["delta"]
            else:
                part[field] = data[field]
    elif kind in {
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
    }:
        if index == len(output):
            output.append(
                {"type": "function_call", "id": data["item_id"], "arguments": ""}
            )
        if "delta" in data:
            output[index]["arguments"] += data["delta"]
        else:
            output[index]["arguments"] = data["arguments"]
    return acc


# LiteLLM does so odd stuff with pydantic objects which result in our auto
# serialization not working correctly. Here we just blindly dump to a dict instead.
def litellm_on_finish_post_processor(value: Any, *, exclude_none: bool = False) -> Any:
    import pydantic

    value_to_finish = value
    if isinstance(value, pydantic.BaseModel):
        value_to_finish = value.model_dump(exclude_none=exclude_none)

    return value_to_finish


def make_wrapper(settings: OpSettings, *, responses_api: bool = False) -> Callable:
    accumulator = (
        litellm_responses_accumulator if responses_api else litellm_accumulator
    )

    def litellm_wrapper(fn: Callable) -> Callable:
        op_kwargs = settings.model_dump()
        op = weave.op(fn, **op_kwargs)
        if responses_api:
            op._set_on_finish_handler(openai_on_finish)
        return _add_accumulator(
            op,  # type: ignore
            make_accumulator=lambda inputs: accumulator,
            should_accumulate=should_use_accumulator,
            on_finish_post_processor=partial(
                litellm_on_finish_post_processor, exclude_none=responses_api
            ),
        )

    return litellm_wrapper


class _LiteLLMPatcher(MultiPatcher):
    def __init__(self, base: OpSettings) -> None:
        super().__init__([])
        self._base = base

    def attempt_patch(self) -> bool:
        try:
            litellm = importlib.import_module("litellm")
        except ImportError:
            return False

        # The import hook may already have called this patcher with the same settings.
        if not self.patchers:
            patchers = []
            for name in ("completion", "acompletion", "responses", "aresponses"):
                if not callable(getattr(litellm, name, None)):
                    continue
                op_settings = self._base.model_copy(
                    update={
                        "name": self._base.name or f"litellm.{name}",
                        "kind": self._base.kind or "llm",
                    }
                )
                patchers.append(
                    SymbolPatcher(
                        lambda: litellm,
                        name,
                        make_wrapper(
                            op_settings,
                            responses_api=name in {"responses", "aresponses"},
                        ),
                    )
                )

            self.patchers = patchers
        return super().attempt_patch()


def get_litellm_patcher(
    settings: IntegrationSettings | None = None,
) -> MultiPatcher | NoOpPatcher:
    if settings is None:
        settings = IntegrationSettings()

    if not settings.enabled:
        return NoOpPatcher()

    global _litellm_patcher  # noqa: PLW0603
    if _litellm_patcher is not None:
        return _litellm_patcher

    base = with_integration_metadata(settings.op_settings, LITELLM_INTEGRATION)

    _litellm_patcher = _LiteLLMPatcher(base)
    return _litellm_patcher

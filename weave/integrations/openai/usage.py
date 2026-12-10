from typing import Any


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

from __future__ import annotations

import copy
import dataclasses
import datetime
import logging
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future
from functools import cached_property
from typing import TYPE_CHECKING, Any, TypedDict, TypeVar, cast

import pydantic
from pydantic_core import to_jsonable_python

from weave.chat.chat import Chat
from weave.chat.inference_models import InferenceModels
from weave.durability.wal_manager import WALManager
from weave.telemetry import trace_sentry
from weave.trace import settings
from weave.trace.builtin_object_classes.query import Query
from weave.trace.call import (
    DEFAULT_CALLS_PAGE_SIZE,
    Call,
    CallsIter,
    _make_calls_iterator,
    elide_display_name,
    is_eval_call,
    make_client_call,
)
from weave.trace.call_request_validation import validate_call_end, validate_call_start
from weave.trace.casting import (
    CallsFilterLike,
    QueryLike,
    SortByLike,
    cast_to_calls_filter,
    cast_to_query,
    cast_to_sort_by,
)
from weave.trace.concurrent.futures import FutureExecutor
from weave.trace.constants import (
    DEFAULT_AGENT_CUSTOM_ATTR_SCHEMA_LIMIT,
    DEFAULT_AGENT_QUERY_LIMIT,
    DEFAULT_AGENT_STATS_GROUP_LIMIT,
    DEFAULT_CUSTOM_RUNTIME_MAX_TOKENS,
    DEFAULT_SEARCH_LIMIT,
    INVOKING_SPAN_ATTR_KEY,
    MAX_CONVERSATION_CHAT_TURNS,
    MAX_OBJECT_NAME_LENGTH,
    TRACE_CALL_EMOJI,
    TraceStatus,
)
from weave.trace.context import call_context
from weave.trace.custom_runtime import CustomRuntimeID
from weave.trace.errors import (
    DigestMismatchError,
    InvalidExternalRef,
    format_http_error,
)
from weave.trace.feedback import (
    FeedbackQuery,
    RefFeedbackQuery,
    feedback_create_params,
)
from weave.trace.feedback_types import (
    RUNNABLE_FEEDBACK_TYPE_PREFIX,
    runnable_feedback_output_selector,
    runnable_feedback_runnable_ref_selector,
)
from weave.trace.interface_query_builder import (
    exists_expr,
    get_field_expr,
    literal_expr,
)
from weave.trace.object_record import (
    ObjectRecord,
    dataclass_object_record,
    pydantic_object_record,
)
from weave.trace.objectify import maybe_objectify
from weave.trace.op import (
    PostprocessInputsFunc,
    PostprocessOutputFunc,
    as_op,
    is_op,
    is_placeholder_call,
    is_tracing_setting_disabled,
    maybe_unbind_method,
    placeholder_call,
    should_skip_tracing_for_op,
)
from weave.trace.op import op as op_deco
from weave.trace.op_protocol import Op
from weave.trace.project_id_resolver import ProjectIdResolver
from weave.trace.ref_util import (
    clear_refs_on_failure,
    get_ref,
    remove_ref,
    set_ref,
)
from weave.trace.refs import (
    AgentConversationRef,
    AgentSpanRef,
    AgentTurnRef,
    CallRef,
    ObjectRef,
    OpRef,
    Ref,
    TableRef,
)
from weave.trace.registry_links import (
    LinkablePrompt,
    parse_registry_target_path,
    resolve_prompt_ref,
)
from weave.trace.serialization.digest import (
    compute_file_digest,
    compute_object_digest,
    compute_row_digest,
    compute_table_digest,
)
from weave.trace.serialization.json_dict_keys import to_jsonable_with_json_keys
from weave.trace.serialization.serialize import (
    from_json,
    isinstance_namedtuple,
    to_json,
)
from weave.trace.serialization.serializer import get_serializer_for_obj
from weave.trace.settings import (
    client_parallelism,
    should_print_call_link,
    should_redact_pii,
    should_use_parallel_table_upload,
)
from weave.trace.table import Table
from weave.trace.table_upload_chunking import ChunkingConfig, TableChunkManager
from weave.trace.trace_server_converter import universal_ext_to_int_ref_converter
from weave.trace.urls import redirect_call
from weave.trace.util import log_once
from weave.trace.vals import WeaveObject, WeaveTable, make_trace_obj
from weave.trace.wandb_run_context import (
    WandbRunContext,
    check_wandb_run_matches,
    get_global_wb_run_context,
)
from weave.trace.weave_client_send_file_cache import WeaveClientSendFileCache
from weave.trace_server_bindings.async_batch_processor import AsyncBatchProcessor
from weave.trace_server_bindings.call_batch_processor import CallBatchProcessor
from weave.trace_server_bindings.client_interface import TraceServerClientInterface
from weave.trace_server_bindings.http_utils import (
    REMOTE_REQUEST_BYTES_LIMIT,
    ROW_COUNT_CHUNKING_THRESHOLD,
    as_params,
    check_endpoint_exists,
    retry_on_not_found,
)
from weave.trace_server_bindings.link_asset_to_registry import (
    LinkAssetToRegistryReq,
    LinkAssetToRegistryRes,
    LinkAssetToRegistryTarget,
    link_asset_to_registry,
)
from weave.trace_server_bindings.models import StartBatchItem
from weave.utils.attributes_dict import AttributesDict
from weave.utils.capture_info import get_capture_info
from weave.utils.dict_utils import sum_dict_leaves, zip_dicts
from weave.utils.exception import exception_to_json_str
from weave.utils.ids import generate_id
from weave.utils.paginated_iterator import PaginatedIterator
from weave.utils.project_id import from_project_id, to_project_id
from weave.utils.retry import _http_response
from weave.utils.sanitize import REDACTED_VALUE, redact_dataclass_fields, should_redact
from weave.vendor.weave_server_sdk.types import (
    AgentSearchResponse,
    AgentTraceChatRes,
    AnnotationQueueSchema,
    CallEndParams,
    CallStartParams,
    CallUpdateParams,
    CostCreateResponse,
    FileCreateParams,
    FileCreateResponse,
    ObjectCreateParams,
    ObjectCreateResponse,
    TableCreateFromDigestsParams,
    TableCreateParams,
    TableCreateResponse,
    TableUpdateParams,
    V2RuntimeApplyResponse,
    agent_query_params,
    agent_query_response,
    annotation_queue_query_params,
    annotation_queue_stats_response,
    cost_create_params,
    cost_purge_params,
    cost_query_params,
    cost_query_response,
    object_query_params,
    object_query_response,
)
from weave.vendor.weave_server_sdk.types.agents import (
    ConversationChatParams,
    ConversationChatResponse,
    SpanCustomAttrsSchemaResponse,
    SpanStatsResponse,
    TraceChatParams,
    agent_version_query_params,
    agent_version_query_response,
    span_custom_attrs_schema_params,
    span_query_params,
    span_query_response,
    span_stats_params,
)
from weave.vendor.weave_server_sdk.types.annotation_queues import (
    ItemAddResponse,
    item_query_params,
    item_query_response,
)
from weave.vendor.weave_server_sdk.types.call_end_params import EndSummary

# OTel imports — kept top-level under a try/except guard so the module
# loads cleanly when opentelemetry is not installed. When unavailable,
# calls simply carry no invoking-span reference.
try:
    from opentelemetry import context as otel_context
    from opentelemetry import trace as otel_trace

    from weave.trace.otel_context_keys import WEAVE_SERVER_SPAN_KEY

    _OTEL_AVAILABLE = True
except ImportError:
    _OTEL_AVAILABLE = False

if TYPE_CHECKING:
    from weave.evaluation.eval import Evaluation

# Controls if objects can have refs to projects not the WeaveClient project.
# If False, object refs with with mismatching projects will be recreated.
# If True, use existing ref to object in other project.
ALLOW_MIXED_PROJECT_REFS = False

logger = logging.getLogger(__name__)


class NoInternalProjectIDError(Exception):
    """Raised when client-side digest computation cannot proceed because
    no internal project ID has been resolved yet.
    """


class CrossProjectRefError(Exception):
    """Raised when client-side digest computation encounters a ref to a
    different project that cannot be resolved to an internal ID.
    """


# TODO: should be Call, not WeaveObject


def print_call_link(call: Call) -> None:
    if settings.should_print_call_link():
        logger.info("%s %s", TRACE_CALL_EMOJI, call.ui_url)


def _invoking_span_attr() -> dict[str, str] | None:
    """Identity of the OTel span a call starting now was invoked from.

    Recorded on the call so a reader can walk from an agent's `execute_tool`
    span to the op call it invoked. The pair means "this span was current",
    not "this span called exactly this call", so one span maps to every call
    started inside it.

    Nothing is recorded for a span a reader could not use. `is_recording()`
    says the span is alive; `sampled` says it will be exported, which a
    RECORD_ONLY sampler decision withholds; `is_valid` rejects the all-zero
    identity a custom `IdGenerator` can produce. Weave's own server spans are
    skipped because they are not agent spans and an in-process server holds
    one current while user code runs — the hosted eval worker runs
    `Evaluation.evaluate` inside a `@traced` frame. That last one compares
    against the span the server put on the context, not against a flag, so an
    agent span opened *inside* a server frame still links.

    Who installed the tracer provider is deliberately not checked: that is
    process state while the question is about one span, and a user who
    configures OTel themselves and exports to Weave has a reference that does
    resolve. So a missing key and a reference that resolves to nothing are
    both normal states.
    """
    if not _OTEL_AVAILABLE:
        return None
    span = otel_trace.get_current_span()
    if span is otel_context.get_value(WEAVE_SERVER_SPAN_KEY):
        return None
    ctx = span.get_span_context()
    if not (ctx.is_valid and span.is_recording() and ctx.trace_flags.sampled):
        return None
    return {
        "trace_id": otel_trace.format_trace_id(ctx.trace_id),
        "span_id": otel_trace.format_span_id(ctx.span_id),
    }


def _add_scored_by_to_calls_query(
    scored_by: list[str] | str | None, query: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    # This logic might be pushed down to the server soon, but for now it lives here:
    if not scored_by:
        return query

    if isinstance(scored_by, str):
        scored_by = [scored_by]
    exprs = []
    if query is not None:
        exprs.append(query["$expr"])
    for name in scored_by:
        ref = Ref.maybe_parse_uri(name)
        if ref and isinstance(ref, ObjectRef):
            uri = name
            scorer_name = ref.name
            exprs.append(
                {
                    "$eq": (
                        get_field_expr(
                            runnable_feedback_runnable_ref_selector(scorer_name)
                        ),
                        literal_expr(uri),
                    )
                }
            )
        else:
            exprs.append(
                exists_expr(get_field_expr(runnable_feedback_output_selector(name)))
            )
    return {"$expr": {"$and": exprs}}


def _request_values(values: Sequence[Any]) -> list[Any]:
    """Return request values with each model dumped the way the bindings dump one."""
    return [as_params(value) for value in values]


def _build_agent_spans_query(
    agent_name: str | None, query: Query | Mapping[str, Any] | None
) -> Any:
    """Build the ``get_agent_spans`` query from the ``agent_name`` shortcut.

    Mirrors the TS SDK: ``agent_name`` becomes an ``$eq`` on the ``agent_name``
    field, AND-combined with any user-supplied ``query`` when both are present.
    """
    wire_query = None if query is None else cast_to_query(query)
    if agent_name is None:
        return wire_query
    agent_expr = {"$eq": [{"$getField": "agent_name"}, {"$literal": agent_name}]}
    if wire_query is None:
        return {"$expr": agent_expr}
    if "$expr" not in wire_query:
        # A Query dumped without aliases carries `expr_`; validate it and
        # dump it back with aliases (or reject it when no expression exists).
        wire_query = Query.model_validate(wire_query).model_dump(by_alias=True)
    # Keep any other top-level keys so the server sees (and rejects) them,
    # exactly as it does when no `agent_name` is given.
    return {**wire_query, "$expr": {"$and": [agent_expr, wire_query["$expr"]]}}


_AgentListItemT = TypeVar("_AgentListItemT")


def _make_agent_iterator(
    fetch_page: Callable[[int, int], tuple[list[_AgentListItemT], int]],
    *,
    limit_override: int | None,
    offset_override: int | None,
    page_size: int,
) -> PaginatedIterator[_AgentListItemT, _AgentListItemT]:
    """Wrap an offset/limit agent list endpoint as a ``PaginatedIterator``.

    ``fetch_page(offset, limit)`` returns one page of items together with the
    endpoint's ``total_count``. Mirrors ``_make_calls_iterator``: ``len()`` is
    backed by ``total_count``, adjusted for ``offset_override`` and capped by
    ``limit_override``.
    """
    if offset_override is not None and offset_override < 0:
        raise ValueError("offset must be greater than or equal to 0")

    def fetch_func(offset: int, limit: int) -> list[_AgentListItemT]:
        # Add the global offset to the page offset (applied once, here).
        return fetch_page(offset + (offset_override or 0), limit)[0]

    def size_func() -> int:
        # total_count is returned with every page; fetch the cheapest one.
        total = fetch_page(0, 1)[1]
        if limit_override is not None:
            return min(limit_override, max(0, total - (offset_override or 0)))
        if offset_override is not None:
            return max(0, total - offset_override)
        return total

    return PaginatedIterator(
        fetch_func,
        size_func=size_func,
        limit=limit_override,
        page_size=page_size,
    )


# Iterator return types for the paginated agent list methods (mirrors ``CallsIter``).
AgentsIter = PaginatedIterator[agent_query_response.Agent, agent_query_response.Agent]
AgentVersionsIter = PaginatedIterator[
    agent_version_query_response.Version, agent_version_query_response.Version
]
AgentSpansIter = PaginatedIterator[span_query_response.Span, span_query_response.Span]


def get_obj_name(val: Any) -> str:
    name = getattr(val, "name", None)
    if name is None:
        if isinstance(val, ObjectRecord):
            name = val._class_name
        else:
            name = f"{val.__class__.__name__}"
    if not isinstance(name, str):
        raise TypeError(f"Object's name attribute is not a string: {name}")
    return name


def _get_direct_ref(obj: Any) -> Ref | None:
    if isinstance(obj, WeaveTable):
        # TODO: this path is odd. We want to use table_ref when serializing
        # which is the direct ref to the table. But .ref on WeaveTable is
        # the "container ref", ie a ref to the root object that the WeaveTable
        # is within, with extra pointing to the table.
        return obj.table_ref
    return get_ref(obj)


def _remove_empty_ref(obj: ObjectRecord) -> ObjectRecord:
    if hasattr(obj, "ref"):
        if obj.ref is not None:
            raise ValueError(f"Unexpected ref in object record: {obj}")
        else:
            del obj.__dict__["ref"]
    return obj


def map_to_refs(obj: Any) -> Any:
    if isinstance(obj, Ref):
        return obj
    if ref := _get_direct_ref(obj):
        return ref

    if isinstance(obj, ObjectRecord):
        # Here, we expect ref to be empty since it would have short circuited
        # above with `_get_direct_ref`
        return _remove_empty_ref(obj.map_values(map_to_refs))
    elif isinstance(obj, pydantic.BaseModel):
        # Check if this object has a custom serializer registered
        if get_serializer_for_obj(obj) is not None:
            # If it has a custom serializer, don't convert to ObjectRecord
            # Let the serialization layer handle it
            return obj
        obj_record = pydantic_object_record(obj)
        # Here, we expect ref to be empty since it would have short circuited
        # above with `_get_direct_ref`
        obj_record = _remove_empty_ref(obj_record)
        return obj_record.map_values(map_to_refs)
    elif dataclasses.is_dataclass(obj):
        obj_record = dataclass_object_record(obj)
        # Here, we expect ref to be empty since it would have short circuited
        # above with `_get_direct_ref`
        obj_record = _remove_empty_ref(obj_record)
        return obj_record.map_values(map_to_refs)
    elif isinstance(obj, Table):
        return obj.ref
    elif isinstance(obj, WeaveTable):
        return obj.ref
    elif isinstance_namedtuple(obj):
        return {k: map_to_refs(v) for k, v in obj._asdict().items()}
    elif isinstance(obj, (list, tuple)):
        return [map_to_refs(v) for v in obj]
    elif isinstance(obj, dict):
        return {k: map_to_refs(v) for k, v in obj.items()}

    # This path should only be reached if the object is both:
    # 1. A `WeaveObject`; and
    # 2. Has been dirtied (edited in any way), causing obj.ref=None
    elif isinstance(obj, WeaveObject):
        return map_to_refs(obj._val)

    return obj


RESERVED_SUMMARY_USAGE_KEY = "usage"
RESERVED_SUMMARY_STATUS_COUNTS_KEY = "status_counts"

BACKGROUND_PARALLELISM_MIX = 0.5
# Upper bound on thread pool size when auto-calculating parallelism
MAX_AUTO_PARALLELISM = 32
# Extra threads beyond CPU count for I/O-bound work
PARALLELISM_CPU_PADDING = 4


class WeaveClient:
    server: TraceServerClientInterface

    # Main future executor, handling deferred tasks for the client
    future_executor: FutureExecutor
    # Fast-lane executor for operations guaranteed to not defer
    # to child operations, impossible to deadlock
    # Currently only used for create_file operation
    # Mix of main and fastlane workers is set by BACKGROUND_PARALLELISM_MIX
    future_executor_fastlane: FutureExecutor | None

    # Cache of files sent to the server to avoid sending the same file
    # multiple times.
    send_file_cache: WeaveClientSendFileCache

    """
    A client for interacting with the Weave trace server.

    Args:
        entity: The entity name.
        project: The project name.
        server: The server to use for communication.
        ensure_project_exists: Whether to ensure the project exists on the server.
    """

    def __init__(
        self,
        entity: str,
        project: str,
        server: TraceServerClientInterface,
        ensure_project_exists: bool = True,
        *,
        postprocess_inputs: PostprocessInputsFunc | None = None,
        postprocess_output: PostprocessOutputFunc | None = None,
        attributes: dict[str, Any] | None = None,
        api_key: str | None = None,
        _disabled: bool = False,
    ):
        self.entity = entity
        self.project = project
        self._disabled = _disabled
        self.server = server
        self.postprocess_inputs = postprocess_inputs
        self.postprocess_output = postprocess_output
        self.attributes: dict[str, Any] = attributes or {}
        self._anonymous_ops: dict[str, Op] = {}
        self._wandb_run_context: WandbRunContext | None = None
        self.project_id_resolver = ProjectIdResolver(server)
        parallelism_main, parallelism_upload = get_parallelism_settings()
        self.future_executor = FutureExecutor(max_workers=parallelism_main)
        self.future_executor_fastlane = FutureExecutor(max_workers=parallelism_upload)
        self.ensure_project_exists = ensure_project_exists

        # Whether this client may reconstruct code-bearing custom objects (ops, or any
        # type that decodes by running a stored `.py`) on `client.get`. Defaults True:
        # for normal users this only ever runs code from their own traces, so it is
        # safe. Anyone can disable it globally with
        # `WEAVE_ALLOW_UNSAFE_CUSTOM_OBJ_DECODE=false` (data-only objects like
        # images/audio still decode). Enforced in custom_objs.py.
        self._allow_unsafe_custom_obj_decode = True

        if ensure_project_exists:
            resp = self.server.ensure_project_exists(entity, project)
            # Set Client project name with updated project name
            self.project = resp.project_name

        self._server_feedback_processor: AsyncBatchProcessor | None = None
        # This is a short-term hack to get around the fact that we are reaching into
        # the underlying implementation of the specific server to get the feedback processor.
        # The `RemoteHTTPTraceServer` contains a feedback processor and we use that to control
        # some client-side flushing mechanics. We should move this to the interface layer. However,
        # we don't really want the server-side implementations to need to define no-ops as that is
        # even uglier. So we are using this "hasattr" check to avoid forcing the server-side implementations
        # to define no-ops.
        if hasattr(self.server, "get_feedback_processor"):
            self._server_feedback_processor = self.server.get_feedback_processor()
        self.send_file_cache = WeaveClientSendFileCache()

        self._wal: WALManager | None = None
        self._wal_pending_call_ids: set[str] = set()
        if not self._disabled and settings.should_enable_wal():
            if settings.should_disable_wal_sender():
                self._wal = WALManager(self.entity, self.project, api_key=api_key)
                logger.debug("WAL enabled (sender disabled): %s", self._wal.wal_dir)
            else:
                self._wal = WALManager.with_sender(
                    self.entity,
                    self.project,
                    self.server,
                    on_send=self._on_wal_send,
                    api_key=api_key,
                )
                logger.debug("WAL enabled: %s", self._wal.wal_dir)

        # No-op when the feature flag is off (returns immediately).
        if not self._disabled:
            self._warm_project_id_resolver()

    @property
    def is_disabled(self) -> bool:
        """Return whether this client was initialized as disabled."""
        return self._disabled

    def _on_wal_send(self, record_type: str, record: dict) -> None:
        """Callback fired by the WAL sender after a record reaches the server."""
        if record_type != "call_start" or not should_print_call_link():
            return
        try:
            start = record.get("req", {}).get("start", {})
            call_id = start.get("id", "")
            if call_id not in self._wal_pending_call_ids:
                return  # not our call or already printed
            self._wal_pending_call_ids.discard(call_id)
            project_id = start.get("project_id", "")
            entity, project = from_project_id(project_id)
            url = redirect_call(entity, project, call_id)
            logger.info("%s %s", TRACE_CALL_EMOJI, url)
        except Exception:
            pass

    ################ High Level Convenience Methods ################

    @trace_sentry.global_trace_sentry.watch()
    def register_custom_runtime(
        self,
        *,
        name: str,
        base_url: str,
        runtime_ids: Iterable[str | CustomRuntimeID],
        api_key_secret: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> V2RuntimeApplyResponse:
        """Register a custom runtime, replacing its configuration if it exists.

        Runtime IDs omitted from this call are removed. String IDs use the
        default maximum token count; pass ``CustomRuntimeID`` to set it explicitly.
        Inference may use a prior configuration for up to 60 seconds after an
        update.
        """
        normalized_runtime_ids = [
            {"id": runtime_id, "max_tokens": DEFAULT_CUSTOM_RUNTIME_MAX_TOKENS}
            if isinstance(runtime_id, str)
            else as_params(runtime_id)
            for runtime_id in runtime_ids
        ]
        return self.server.custom_runtime_apply(
            {
                "project_id": self.project_id,
                "runtime_name": name,
                "base_url": base_url,
                "api_key_secret": api_key_secret,
                "headers": dict(headers or {}),
                "runtime_ids": normalized_runtime_ids,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def save(self, val: Any, name: str, branch: str = "latest") -> Any:
        """Do not call directly, use weave.publish() instead.

        Args:
            val: The object to save.
            name: The name to save the object under.
            branch: The branch to save the object under. Defaults to "latest".

        Returns:
            A deserialized version of the saved object.
        """
        # Adding a second comment line for developers that is not a docstring:
        # Save an object to the weave server and return a deserialized version of it.

        # Note: This is sort of a weird method because:
        # 1. It returns a deserialized version of the object (which will often not pass type-checks)
        # 2. It is slow (because it re-downloads the object from the weave server)
        # 3. It explicitly filters out non ObjectRefs, which seems like a useless constraint.
        #
        # Because of these reasons, `weave.publish()` directly calls `_save_object()`
        # and then returns the raw ObjectRef. I (Tim) think we should consider refactoring
        # `save()`. I am not sure when as an end user you would ever want to use this method.

        ref = self._save_object(val, name, branch)
        if not isinstance(ref, ObjectRef):
            raise TypeError(f"Expected ObjectRef, got {ref}")
        return self.get(ref)

    @trace_sentry.global_trace_sentry.watch()
    def get(self, ref: ObjectRef, *, objectify: bool = True) -> Any:
        project_id = to_project_id(ref.entity, ref.project)
        # Always retry on 404: the `publish(); ref.get()` pattern races against
        # server-side eventual consistency, and the 250ms cost on a genuinely
        # missing ref is not user-visible.
        try:
            read_res = retry_on_not_found(self.server.obj_read)(
                {
                    "project_id": project_id,
                    "object_id": ref.name,
                    "digest": ref.digest,
                    "metadata_only": False,
                    "include_tags_and_aliases": False,
                }
            )
        except Exception as e:
            # The Stainless client's APIStatusError is not an httpx.HTTPStatusError.
            response = _http_response(e)
            if response is not None:
                raise ValueError(
                    format_http_error(
                        response,
                        f"Unable to read object for ref uri: {ref.uri}",
                    )
                ) from None
            raise

        # At this point, `ref.digest` is one of three things:
        # 1. "latest" - the user asked for the latest version of the object
        # 2. "v###" - the user asked for a specific version of the object
        # 3. The actual digest.
        #
        # However, we always want to resolve the ref to the digest. So
        # here, we just directly assign the digest.
        ref = dataclasses.replace(ref, _digest=read_res.obj.digest)

        # If there is a ref-extra, we should resolve it. Rather than walking
        # the object, it is more efficient to directly query for the data and
        # let the server resolve it.
        if ref.extra:
            try:
                ref_read_res = self.server.refs_read_batch({"refs": [ref.uri]})
            except Exception as e:
                response = _http_response(e)
                if response is not None and response.status_code == 404:
                    raise ValueError(
                        f"Unable to find object for ref uri: {ref.uri}"
                    ) from None
                raise
            if not ref_read_res.vals:
                raise ValueError(f"Unable to find object for ref uri: {ref.uri}")
            data = ref_read_res.vals[0]
        else:
            data = read_res.obj.val

        val = from_json(data, project_id, self.server)
        weave_obj = make_trace_obj(val, ref, self.server, None)
        if objectify:
            return maybe_objectify(weave_obj)
        return weave_obj

    ################ Query API ################

    def get_evaluation(self, uri: str) -> Evaluation:
        """Retrieve a specific Evaluation object by its URI.

        Evaluation URIs typically follow the format:
        `weave:///entity/project/object/Evaluation:version`

        You can also get the evaluation by its "friendly" name:
        get_evaluation("Evaluation:v1")

        Args:
            uri (str): The unique resource identifier of the evaluation to retrieve.

        Returns:
            Evaluation: The Evaluation object corresponding to the provided URI.

        Raises:
            TypeError: If the object at the URI is not an Evaluation instance.
            ValueError: If the URI is invalid or the object cannot be found.

        Examples:
            ```python
            client = weave.init("my-project")
            evaluation = client.get_evaluation("weave:///entity/project/object/my-eval:v1")
            print(evaluation.name)
            ```
        """
        import weave

        res = weave.ref(uri).get()
        if not isinstance(res, weave.Evaluation):
            raise TypeError(f"Expected Evaluation, got {type(res)}")
        return res

    # TODO: Make into EvaluationsIter
    # TODO: Add option to select a subset of evaluations
    def get_evaluations(self) -> list[Evaluation]:
        """Retrieve all Evaluation objects from the current project.

        Returns:
            list[Evaluation]: A list of all Evaluation objects in the current project.
                Empty list if no evaluations are found or if all conversions fail.

        Examples:
            ```python
            client = weave.init("my-project")
            evaluations = client.get_evaluations()
            print(f"Found {len(evaluations)} evaluations")
            for eval in evaluations:
                print(f"Evaluation: {eval.name}")
            ```
        """
        eval_objs = self._objects(filter={"base_object_classes": ["Evaluation"]})

        lst = []
        for obj in eval_objs:
            # It's unfortunate we have to do this, but it's currently the easiest
            # way get the correct behaviour given our serialization layer...
            entity, project = from_project_id(obj.project_id)
            ref = ObjectRef(
                entity=entity,
                project=project,
                name=cast("dict[str, Any]", obj.val)["name"],
                _digest=obj.digest,
            )
            try:
                evaluation_obj = ref.get()
            except Exception:
                logger.exception("Failed to convert %s to Evaluation", obj)
            else:
                lst.append(evaluation_obj)
        return lst

    @trace_sentry.global_trace_sentry.watch()
    def get_calls(
        self,
        *,
        filter: CallsFilterLike | None = None,
        limit: int | None = None,
        offset: int | None = None,
        sort_by: list[SortByLike] | None = None,
        query: QueryLike | None = None,
        include_costs: bool = False,
        include_feedback: bool = False,
        include_storage_size: bool = False,
        include_total_storage_size: bool = False,
        include_usernames: bool = False,
        columns: list[str] | None = None,
        expand_columns: list[str] | None = None,
        return_expanded_column_values: bool = True,
        scored_by: str | list[str] | None = None,
        page_size: int = DEFAULT_CALLS_PAGE_SIZE,
    ) -> CallsIter:
        """Retrieve a list of traced calls (operations) for this project.

        This method provides a powerful and flexible interface for querying trace data.
        It supports pagination, filtering, sorting, field projection, and scoring metadata,
        and can be used to power custom trace UIs or analysis tools.

        Performance Tip: Specify `columns` and use `filter` or `query` to reduce result size.

        Args:
            `filter`: High-level filter for narrowing results by fields like `op_name`, `parent_ids`, etc.
            `limit`: Maximum number of calls to return.
            `offset`: Number of calls to skip before returning results (used for pagination).
            `sort_by`: List of fields to sort the results by (e.g., `started_at desc`).
            `query`: A mongo-like expression for advanced filtering. Not all Mongo operators are supported.
            `include_costs`: If True, includes token/cost info in `summary.weave`.
            `include_feedback`: If True, includes feedback in `summary.weave.feedback`.
            `include_storage_size`: If True, includes the storage size for a call.
            `include_total_storage_size`: If True, includes the total storage size for a trace.
            `include_usernames`: If True, attempts to resolve each call's `wb_user_id` to a `wb_username`.
            `columns`: List of fields to return per call. Reducing this can significantly improve performance.
                    (Some fields like `id`, `trace_id`, `op_name`, and `started_at` are always included.)
            `scored_by`: Filter by one or more scorers (name or ref URI). Multiple scorers are AND-ed.
            `page_size`: Number of calls fetched per page. Tune this for performance in large queries.

        Returns:
            `CallsIter`: An iterator over `Call` objects. Supports slicing, iteration, and `.to_pandas()`.

        Example:
            ```python
            calls = client.get_calls(
                filter={"op_names": ["my_op"]},
                columns=["inputs", "output", "summary"],
                limit=100,
            )
            for call in calls:
                print(call.inputs, call.output)
            ```
        """
        if filter is None:
            filter = {}
        # The request is JSON, so a set or other iterable of names goes as a list.
        if columns is not None and not isinstance(columns, (list, str)):
            columns = list(columns)
        if expand_columns is not None and not isinstance(expand_columns, (list, str)):
            expand_columns = list(expand_columns)

        query = _add_scored_by_to_calls_query(
            scored_by, None if query is None else cast_to_query(query)
        )

        return _make_calls_iterator(
            self.server,
            self.project_id,
            filter=cast_to_calls_filter(filter),
            limit_override=limit,
            offset_override=offset,
            sort_by=None if sort_by is None else [cast_to_sort_by(s) for s in sort_by],
            query=query,
            include_costs=include_costs,
            include_feedback=include_feedback,
            include_storage_size=include_storage_size,
            include_total_storage_size=include_total_storage_size,
            include_usernames=include_usernames,
            columns=columns,
            expand_columns=expand_columns,
            return_expanded_column_values=return_expanded_column_values,
            page_size=page_size,
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_call(
        self,
        call_id: str,
        include_costs: bool = False,
        include_feedback: bool = False,
        columns: list[str] | None = None,
    ) -> WeaveObject:
        """Get a single call by its ID.

        Args:
            call_id: The ID of the call to get.
            include_costs: If true, cost info is included at summary.weave
            include_feedback: If true, feedback info is included at summary.weave.feedback
            columns: A list of columns to include in the response. If None,
               all columns are included. Specifying fewer columns may be more performant.
               Some columns are always included: id, project_id, trace_id, op_name, started_at

        Returns:
            A call object.
        """
        # The request is JSON, so a set or other iterable of names goes as a list.
        if columns is not None and not isinstance(columns, (list, str)):
            columns = list(columns)
        calls = list(
            self.server.calls_query_stream(
                {
                    "project_id": self.project_id,
                    "filter": cast_to_calls_filter({"call_ids": [call_id]}),
                    "limit": None,
                    "offset": None,
                    "latest_only": False,
                    "sort_by": None,
                    "query": None,
                    "include_costs": include_costs,
                    "include_feedback": include_feedback,
                    "include_storage_size": False,
                    "include_total_storage_size": False,
                    "include_usernames": False,
                    "columns": columns,
                    "expand_columns": None,
                    "return_expanded_column_values": True,
                }
            )
        )
        if not calls:
            raise ValueError(f"Call not found: {call_id}")
        response_call = calls[0]
        return make_client_call(self.entity, self.project, response_call, self.server)

    @trace_sentry.global_trace_sentry.watch()
    def get_agents(
        self,
        *,
        agent_name: str | None = None,
        sort_by: list[agent_query_params.SortBy] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        page_size: int = DEFAULT_AGENT_QUERY_LIMIT,
    ) -> AgentsIter:
        """List agents in this project with aggregated stats.

        Returns a `PaginatedIterator` (like `get_calls`) that transparently
        fetches pages as you consume it; `len(...)` reports the total agent
        count, and indexing/slicing are supported.

        Args:
            agent_name: If set, restrict results to this agent.
            sort_by: Fields to sort the results by.
            limit: Maximum number of agents to yield. `None` yields all.
            offset: Number of agents to skip before yielding (for pagination).
            page_size: Number of agents fetched per request.

        Returns:
            A `PaginatedIterator` over `Agent`.

        Example:
            ```python
            client = weave.init("entity/project")
            for agent in client.get_agents(limit=20):
                print(agent.agent_name, agent.total_input_tokens)
            ```
        """
        sort_by_values = cast(
            "list[agent_query_params.SortBy] | None",
            None if sort_by is None else [cast_to_sort_by(s) for s in sort_by],
        )

        def fetch_page(
            offset: int, page_limit: int
        ) -> tuple[list[agent_query_response.Agent], int]:
            res = self.server.agent_agents_query(
                {
                    "project_id": self.project_id,
                    "filters": (
                        {"agent_name": agent_name} if agent_name is not None else None
                    ),
                    "sort_by": sort_by_values,
                    "limit": page_limit,
                    "offset": offset,
                    "include_costs": False,
                }
            )
            return res.agents, res.total_count

        return _make_agent_iterator(
            fetch_page,
            limit_override=limit,
            offset_override=offset,
            page_size=page_size,
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_agent_versions(
        self,
        *,
        agent_name: str,
        sort_by: list[agent_version_query_params.SortBy] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        page_size: int = DEFAULT_AGENT_QUERY_LIMIT,
    ) -> AgentVersionsIter:
        """List versions for a single agent, with aggregated stats.

        Returns a `PaginatedIterator` (like `get_calls`) that fetches pages as
        you consume it; `len(...)` reports the total version count.

        Args:
            agent_name: The agent whose versions to list.
            sort_by: Fields to sort the results by.
            limit: Maximum number of versions to yield. `None` yields all.
            offset: Number of versions to skip before yielding (for pagination).
            page_size: Number of versions fetched per request.

        Returns:
            A `PaginatedIterator` over `Version`.

        Example:
            ```python
            client = weave.init("entity/project")
            for version in client.get_agent_versions(agent_name="my-agent"):
                print(version.agent_version, version.total_input_tokens)
            ```
        """
        sort_by_values = cast(
            "list[agent_version_query_params.SortBy] | None",
            None if sort_by is None else [cast_to_sort_by(s) for s in sort_by],
        )

        def fetch_page(
            offset: int, page_limit: int
        ) -> tuple[list[agent_version_query_response.Version], int]:
            res = self.server.agent_versions_query(
                {
                    "project_id": self.project_id,
                    "agent_name": agent_name,
                    "sort_by": sort_by_values,
                    "limit": page_limit,
                    "offset": offset,
                    "include_costs": False,
                }
            )
            return res.versions, res.total_count

        return _make_agent_iterator(
            fetch_page,
            limit_override=limit,
            offset_override=offset,
            page_size=page_size,
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_agent_spans(
        self,
        *,
        agent_name: str | None = None,
        query: Query | None = None,
        sort_by: list[span_query_params.SortBy] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        page_size: int = DEFAULT_AGENT_QUERY_LIMIT,
    ) -> AgentSpansIter:
        """Query agent spans for this project, optionally filtered.

        Returns a `PaginatedIterator` (like `get_calls`) that fetches pages as
        you consume it; `len(...)` reports the total span count.

        Args:
            agent_name: If set, restrict results to this agent (a convenience
                shortcut for a `query` on the `agent_name` field).
            query: A mongo-style filter expression. Combined with `agent_name`
                via `$and` when both are provided.
            sort_by: Fields to sort the results by.
            limit: Maximum number of spans to yield. `None` yields all.
            offset: Number of spans to skip before yielding (for pagination).
            page_size: Number of spans fetched per request.

        Returns:
            A `PaginatedIterator` over `Span`.

        Example:
            ```python
            client = weave.init("entity/project")
            for span in client.get_agent_spans(agent_name="my-agent"):
                print(span.span_id, span.span_name, span.input_tokens)
            ```
        """
        spans_query = _build_agent_spans_query(agent_name, query)
        sort_by_values = cast(
            "list[span_query_params.SortBy] | None",
            None if sort_by is None else [cast_to_sort_by(s) for s in sort_by],
        )

        def fetch_page(
            offset: int, page_limit: int
        ) -> tuple[list[span_query_response.Span], int]:
            res = self.server.agent_spans_query(
                {
                    "project_id": self.project_id,
                    "query": spans_query,
                    "group_by": None,
                    "measures": [],
                    "group_filters": [],
                    "group_distributions": [],
                    "custom_attr_columns": [],
                    "include_details": False,
                    "include_costs": False,
                    "sort_by": sort_by_values,
                    "limit": page_limit,
                    "offset": offset,
                    "started_after": None,
                    "started_before": None,
                    "signal_filters": None,
                    "insight_filters": [],
                }
            )
            return res.spans, res.total_count

        return _make_agent_iterator(
            fetch_page,
            limit_override=limit,
            offset_override=offset,
            page_size=page_size,
        )

    @trace_sentry.global_trace_sentry.watch()
    @pydantic.validate_call
    def get_agent_turn(
        self,
        *,
        trace_id: str,
        include_feedback: bool = False,
    ) -> AgentTraceChatRes:
        """Get the structured chat view (messages) for a single turn.

        A turn corresponds to one trace.

        Args:
            trace_id: The trace whose chat view to fetch.
            include_feedback: If true, include feedback on the messages.

        Returns:
            An `AgentTraceChatRes` with the ordered `messages` for the turn.

        Example:
            ```python
            client = weave.init("entity/project")
            resp = client.get_agent_turn(trace_id="...", include_feedback=True)
            for message in resp.messages:
                print(message.type)
            ```
        """
        return self.server.agent_traces_chat(
            # The vendored SDK is generated from core and may lag this server's API.
            cast(
                TraceChatParams,
                {
                    "project_id": self.project_id,
                    "trace_id": trace_id,
                    "include_feedback": include_feedback,
                    "include_model_tool_calls": False,
                },
            )
        )

    @trace_sentry.global_trace_sentry.watch()
    @pydantic.validate_call
    def get_agent_turns(
        self,
        *,
        conversation_id: str,
        limit: int = MAX_CONVERSATION_CHAT_TURNS,
        offset: int = 0,
        include_feedback: bool = False,
    ) -> ConversationChatResponse:
        """Get the multi-turn chat view for a conversation.

        Each turn corresponds to one trace.

        Args:
            conversation_id: The conversation whose turns to fetch.
            limit: Maximum number of turns to return.
            offset: Number of most-recent turns to skip (for pagination).
            include_feedback: If true, include feedback on the messages.

        Returns:
            A `ConversationChatResponse` with the ordered `turns`.

        Example:
            ```python
            client = weave.init("entity/project")
            resp = client.get_agent_turns(conversation_id="...", limit=20)
            for turn in resp.turns:
                for message in turn.messages:
                    print(message.type)
            ```
        """
        return self.server.agent_conversation_chat(
            # The vendored SDK is generated from core and may lag this server's API.
            cast(
                ConversationChatParams,
                {
                    "project_id": self.project_id,
                    "conversation_id": conversation_id,
                    "limit": limit,
                    "offset": offset,
                    "include_feedback": include_feedback,
                    "include_model_tool_calls": False,
                },
            )
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_agent_span_stats(
        self,
        *,
        start: datetime.datetime,
        metrics: list[span_stats_params.Metric],
        end: datetime.datetime | None = None,
        query: Query | None = None,
        group_by: list[span_stats_params.GroupBy] | None = None,
        granularity: int | None = None,
        timezone: str = "UTC",
    ) -> SpanStatsResponse:
        """Compute chart-ready aggregations over agent spans.

        Covers the common time-series / grouped-metric case. For numeric-bucket
        stats or other advanced options, call ``server.agent_spans_stats``
        directly.

        Args:
            start: Start of the time range (inclusive).
            metrics: One or more metrics to aggregate (e.g. token sums).
            end: End of the time range. Defaults to now when omitted.
            query: A mongo-style filter expression to restrict the spans.
            group_by: Span fields to group the aggregations by.
            granularity: Time-bucket width in seconds for time-series stats.
            timezone: IANA timezone used to align time buckets.

        Returns:
            A ``SpanStatsResponse`` with `columns` and `rows`.

        Example:
            ```python
            client = weave.init("entity/project")
            resp = client.get_agent_span_stats(start=start, metrics=metrics)
            for row in resp.rows:
                print(row)
            ```
        """
        return self.server.agent_spans_stats(
            {
                "project_id": self.project_id,
                "query": cast(
                    "span_stats_params.Query | None",
                    None if query is None else cast_to_query(query),
                ),
                "start": start,
                "end": end,
                "granularity": granularity,
                "timezone": timezone,
                "group_by": _request_values(group_by or []),
                "metrics": _request_values(metrics),
                "group_limit": DEFAULT_AGENT_STATS_GROUP_LIMIT,
                "bucket_by": None,
                "group_filters": [],
                "signal_filters": None,
                "insight_filters": [],
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_agent_custom_attributes(
        self,
        *,
        query: Query | None = None,
        started_after: datetime.datetime | None = None,
        started_before: datetime.datetime | None = None,
        limit: int = DEFAULT_AGENT_CUSTOM_ATTR_SCHEMA_LIMIT,
        offset: int = 0,
    ) -> SpanCustomAttrsSchemaResponse:
        """Discover typed custom-attribute keys on matching agent spans.

        Useful for populating filter/column pickers: returns the custom
        attribute keys (and their value types) seen on the selected spans.

        Args:
            query: A mongo-style filter expression to restrict the spans.
            started_after: Only consider spans started at/after this time.
            started_before: Only consider spans started before this time.
            limit: Maximum number of attribute keys to return.
            offset: Number of keys to skip (for pagination).

        Returns:
            A ``SpanCustomAttrsSchemaResponse`` with `attributes` and `has_more`.

        Example:
            ```python
            client = weave.init("entity/project")
            resp = client.get_agent_custom_attributes()
            for attr in resp.attributes:
                print(attr.key, attr.value_type, attr.span_count)
            ```
        """
        return self.server.agent_custom_attrs_schema(
            {
                "project_id": self.project_id,
                "query": cast(
                    "span_custom_attrs_schema_params.Query | None",
                    None if query is None else cast_to_query(query),
                ),
                "started_after": started_after,
                "started_before": started_before,
                "limit": limit,
                "offset": offset,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    @pydantic.validate_call
    def search_agents(
        self,
        *,
        query: str = "",
        agent_name: str | None = None,
        conversation_id: str | None = None,
        trace_id: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        offset: int = 0,
    ) -> AgentSearchResponse:
        """Search agent messages by content, grouped by conversation.

        Searches message content (and/or the structured filters below) and
        returns matching conversations with their matched messages. An empty
        ``query`` turns this into structured retrieval over the filters.

        Args:
            query: Substring to match in message content. Empty matches all.
            agent_name: Restrict to messages from this agent.
            conversation_id: Restrict to a single conversation.
            trace_id: Restrict to a single trace.
            limit: Maximum number of matching messages to consider.
            offset: Number of matches to skip (for pagination).

        Returns:
            An ``AgentSearchResponse`` with `results` (matched conversations).

        Example:
            ```python
            client = weave.init("entity/project")
            resp = client.search_agents(query="timeout", agent_name="my-agent")
            for conversation in resp.results:
                print(conversation.conversation_id, conversation.matched_messages)
            ```
        """
        return self.server.agent_search(
            {
                "project_id": self.project_id,
                "query": query,
                "trace_id": trace_id,
                "roles": None,
                "conversation_id": conversation_id,
                "agent_name": agent_name,
                "provider_name": None,
                "request_model": None,
                "truncate_content": True,
                "started_after": None,
                "started_before": None,
                "limit": limit,
                "offset": offset,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def create_annotation_queue(
        self,
        *,
        name: str,
        scorer_refs: list[str],
        description: str = "",
    ) -> str:
        """Create an annotation queue for this project.

        Args:
            name: Display name for the queue.
            scorer_refs: Weave refs for the scorers/annotation fields reviewers complete.
            description: Optional reviewer guidelines or queue description.

        Returns:
            The ID of the created annotation queue.
        """
        res = self.server.annotation_queue_create(
            {
                "project_id": self.project_id,
                "name": name,
                "description": description,
                "scorer_refs": scorer_refs,
                "wb_user_id": None,
            }
        )
        return res.id

    @trace_sentry.global_trace_sentry.watch()
    def get_annotation_queue(self, queue_id: str) -> AnnotationQueueSchema:
        """Read a single annotation queue by ID."""
        res = self.server.annotation_queue_read(
            {"project_id": self.project_id, "queue_id": queue_id}
        )
        return res.queue

    @trace_sentry.global_trace_sentry.watch()
    def list_annotation_queues(
        self,
        *,
        name: str | None = None,
        sort_by: list[annotation_queue_query_params.SortBy] | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[AnnotationQueueSchema]:
        """List annotation queues for this project."""
        return list(
            self.server.annotation_queues_query_stream(
                {
                    "project_id": self.project_id,
                    "name": name,
                    "sort_by": None
                    if sort_by is None
                    else [cast_to_sort_by(s) for s in sort_by],
                    "limit": limit,
                    "offset": offset,
                }
            )
        )

    @trace_sentry.global_trace_sentry.watch()
    def update_annotation_queue(
        self,
        queue_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        scorer_refs: list[str] | None = None,
    ) -> AnnotationQueueSchema:
        """Update annotation queue metadata."""
        res = self.server.annotation_queue_update(
            {
                "project_id": self.project_id,
                "queue_id": queue_id,
                "name": name,
                "description": description,
                "scorer_refs": scorer_refs,
            }
        )
        return res.queue

    @trace_sentry.global_trace_sentry.watch()
    def delete_annotation_queue(self, queue_id: str) -> AnnotationQueueSchema:
        """Soft-delete an annotation queue."""
        res = self.server.annotation_queue_delete(
            {"project_id": self.project_id, "queue_id": queue_id}
        )
        return res.queue

    @trace_sentry.global_trace_sentry.watch()
    def add_calls_to_annotation_queue(
        self,
        queue_id: str,
        *,
        call_ids: list[str],
        display_fields: list[str],
    ) -> ItemAddResponse:
        """Add calls to an annotation queue.

        Args:
            queue_id: Annotation queue ID.
            call_ids: Call IDs to add to the queue.
            display_fields: JSON paths to show reviewers, such as
                ``inputs.prompt`` or ``output.text``.
        """
        # Ensure newly created calls are persisted before queue membership is created.
        self._flush()
        return self.server.annotation_queue_add_calls(
            {
                "project_id": self.project_id,
                "call_ids": call_ids,
                "display_fields": display_fields,
                "queue_id": queue_id,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def list_annotation_queue_items(
        self,
        queue_id: str,
        *,
        filter: item_query_params.Filter | None = None,
        sort_by: list[item_query_params.SortBy] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        include_position: bool = False,
    ) -> list[item_query_response.Item]:
        """List calls assigned to an annotation queue."""
        res = self.server.annotation_queue_items_query(
            {
                "project_id": self.project_id,
                "filter": None
                if filter is None
                else cast(item_query_params.Filter, as_params(filter)),
                "sort_by": None
                if sort_by is None
                else [cast_to_sort_by(s) for s in sort_by],
                "limit": limit,
                "offset": offset,
                "include_position": include_position,
                "queue_id": queue_id,
            }
        )
        return res.items

    @trace_sentry.global_trace_sentry.watch()
    def get_annotation_queue_stats(
        self, queue_ids: list[str]
    ) -> list[annotation_queue_stats_response.Stat]:
        """Get item completion stats for annotation queues."""
        res = self.server.annotation_queues_stats(
            {"project_id": self.project_id, "queue_ids": queue_ids}
        )
        return res.stats

    @trace_sentry.global_trace_sentry.watch()
    def create_call(
        self,
        op: str | Op,
        inputs: dict[str, Any],
        parent: Call | None = None,
        attributes: dict[str, Any] | None = None,
        display_name: str | Callable[[Call], str] | None = None,
        *,
        use_stack: bool = True,
        _call_id_override: str | None = None,
        started_at: datetime.datetime | None = None,
    ) -> Call:
        """Create, log, and push a call onto the runtime stack.

        Args:
            op: The operation producing the call, or the name of an anonymous operation.
            inputs: The inputs to the operation.
            parent: The parent call. If parent is not provided, the current run is used as the parent.
            display_name: The display name for the call. Defaults to None.
            attributes: The attributes for the call. Defaults to None.
            use_stack: Whether to push the call onto the runtime stack. Defaults to True.
            started_at: Override the call start time. If None, uses current time.

        Returns:
            The created Call object.
        """
        if self.is_disabled:
            return placeholder_call()

        if is_tracing_setting_disabled() or (
            is_op(op) and should_skip_tracing_for_op(cast(Op, op))
        ):
            return placeholder_call()

        if isinstance(op, str):
            if op not in self._anonymous_ops:
                self._anonymous_ops[op] = _build_anonymous_op(op)
            op = self._anonymous_ops[op]

        unbound_op = maybe_unbind_method(op)
        op_def_ref = self._save_op(unbound_op)

        inputs_sensitive_keys_redacted = redact_sensitive_keys(inputs)

        if op.postprocess_inputs:
            inputs_postprocessed = op.postprocess_inputs(inputs_sensitive_keys_redacted)
        else:
            inputs_postprocessed = inputs_sensitive_keys_redacted

        if self.postprocess_inputs:
            inputs_postprocessed = self.postprocess_inputs(inputs_postprocessed)

        self._save_nested_objects(inputs_postprocessed)
        inputs_with_refs = map_to_refs(inputs_postprocessed)

        if parent is None and use_stack:
            parent = call_context.get_current_call()

        if parent:
            trace_id = parent.trace_id
            parent_id = parent.id
        else:
            # Trace-root invariant: when a caller pre-allocates the call id
            # via ``_call_id_override``, ``trace_id`` must match. The
            # frontend's "show me everything in this trace" queries land on
            # ``trace_id``, so trace roots with ``trace_id != id`` would
            # leave the trace tree partially / wrongly populated. Without
            # this, callers needing the invariant have to bypass
            # ``create_call`` and emit ``call_start`` directly.
            trace_id = _call_id_override or generate_id()
            parent_id = None

        if not attributes:
            attributes = {}

        # First create an AttributesDict with the client's default attributes, then update with
        # per-call attributes. Per-call attributes take precedence over the client defaults.
        attributes_dict = AttributesDict(**zip_dicts(self.attributes, attributes))

        for k, v in get_capture_info().items():
            attributes_dict._set_weave_item(k, v)

        # Dropped first: this key is ours to write, never a caller's to supply.
        attributes_dict["weave"].pop(INVOKING_SPAN_ATTR_KEY, None)
        if (invoking_span := _invoking_span_attr()) is not None:
            attributes_dict._set_weave_item(INVOKING_SPAN_ATTR_KEY, invoking_span)

        # Skip the future allocation once the op's digest is resolved (any
        # call after the first). Reading `.uri` directly is a no-op string
        # build for an already-resolved ref.
        op_name_future: str | Future[str]
        if op_def_ref.is_digest_resolved:
            op_name_future = op_def_ref.uri
        else:
            op_name_future = self.future_executor.defer(lambda: op_def_ref.uri)

        # Get thread_id from context
        thread_id = call_context.get_thread_id()
        current_turn_id = call_context.get_turn_id()

        call_id = _call_id_override or generate_id()

        # Determine turn_id: call becomes a turn if thread boundary is crossed
        if thread_id is None:
            # No thread context, no turn_id
            turn_id = None
        elif parent is None or parent.thread_id != thread_id:
            # This is a turn call - use its own ID as turn_id
            turn_id = call_id
            call_context.set_turn_id(call_id)
        else:
            # Inherit turn_id from context
            turn_id = current_turn_id

        call = Call(
            _op_name=op_name_future,
            project_id=self.project_id,
            trace_id=trace_id,
            parent_id=parent_id,
            id=call_id,
            # It feels like this should be inputs_postprocessed, not the refs.
            inputs=inputs_with_refs,
            attributes=attributes_dict,
            thread_id=thread_id,
            turn_id=turn_id,
        )
        # Disallow further modification of attributes after the call is created
        attributes_dict.freeze()
        # feels like this should be in post init, but keping here
        # because the func needs to be resolved for schema insert below
        if callable(name_func := display_name):
            display_name = name_func(call)
        call.display_name = display_name

        if parent is not None:
            parent._children.append(call)

        wb_run_context = self._get_current_wb_run_context()
        if wb_run_context:
            current_wb_run_id = f"{self.entity}/{self.project}/{wb_run_context.run_id}"
            current_wb_run_step = wb_run_context.step
            check_wandb_run_matches(current_wb_run_id, self.entity, self.project)
        else:
            current_wb_run_id = None
            current_wb_run_step = None

        if started_at is None:
            started_at = datetime.datetime.now(tz=datetime.timezone.utc)
        call.started_at = started_at
        project_id = self.project_id

        should_print_call_link_ = should_print_call_link()
        current_call = call_context.get_current_call()

        # Check if using CallBatchProcessor with non-eager mode (calls_complete path)
        # In this case, we delay printing the call link until finish_call
        uses_calls_complete_path = (
            isinstance(_get_call_processor(self.server), CallBatchProcessor)
            and not op.eager_call_start
        )

        def send_start_call() -> bool:
            maybe_redacted_inputs_with_refs = inputs_with_refs
            if should_redact_pii():
                from weave.utils.pii_redaction import redact_pii

                maybe_redacted_inputs_with_refs = redact_pii(inputs_with_refs)

            inputs_json = to_json(
                maybe_redacted_inputs_with_refs, project_id, self, use_dictify=False
            )
            call_start_req: CallStartParams = {
                "start": {
                    "project_id": project_id,
                    "id": call_id,
                    "op_name": op_def_ref.uri,
                    "display_name": cast("str | None", call.display_name),
                    "trace_id": trace_id,
                    "parent_id": parent_id,
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "started_at": started_at,
                    "attributes": to_jsonable_python(attributes_dict.unwrap()),
                    "inputs": to_jsonable_python(inputs_json),
                    "otel_dump": None,
                    "wb_user_id": None,
                    "wb_run_id": current_wb_run_id,
                    "wb_run_step": current_wb_run_step,
                }
            }

            validate_call_start(call_start_req)

            # WAL path: persist to disk; the sender replays to the server.
            if self._wal is not None:
                self._wal.write("call_start", call_start_req)
                if not current_call:  # root call
                    self._wal_pending_call_ids.add(call_id)
            else:
                # eager_call_start is a client-side hint that tells the batch processor
                # to send this call's start immediately (for long-running ops like evals)
                # Ugly that we have to reach down to the processor level here, but otherwise
                # we need to change the interface itself.
                call_processor = _get_call_processor(self.server)
                if call_processor is not None:
                    eager = op.eager_call_start
                    call_processor.enqueue_start(
                        StartBatchItem(req=call_start_req), eager_call_start=eager
                    )
                else:
                    self.server.call_start(call_start_req)

            return True

        def on_complete(f: Future) -> None:
            try:
                root_call_did_not_error = f.result() and not current_call
                # For calls_complete path (non-eager CallBatchProcessor), the link is
                # printed in finish_call after the complete call is queued to ensure
                if (
                    root_call_did_not_error
                    and should_print_call_link_
                    and not uses_calls_complete_path
                    and self._wal is None
                ):
                    print_call_link(call)
            except Exception:
                pass

        fut = self.future_executor.defer(send_start_call)
        fut.add_done_callback(on_complete)

        if use_stack:
            call_context.push_call(call)

        return call

    @trace_sentry.global_trace_sentry.watch()
    def finish_call(
        self,
        call: Call,
        output: Any = None,
        exception: BaseException | None = None,
        *,
        op: Op | None = None,
        ended_at: datetime.datetime | None = None,
    ) -> None:
        """Finalize a call and persist its results.

        Any values present in ``call.summary`` are deep-merged with computed
        summary statistics (e.g. usage and status counts) before being written
        to the database.
        """
        if self.is_disabled:
            return None

        if (
            is_tracing_setting_disabled()
            or (op is not None and should_skip_tracing_for_op(op))
            or is_placeholder_call(call)
        ):
            return None

        if ended_at is None:
            ended_at = datetime.datetime.now(tz=datetime.timezone.utc)
        call.ended_at = ended_at
        original_output = output

        if op is not None and op.postprocess_output:
            postprocessed_output = op.postprocess_output(original_output)
        else:
            postprocessed_output = original_output

        if self.postprocess_output:
            postprocessed_output = self.postprocess_output(postprocessed_output)

        self._save_nested_objects(postprocessed_output)
        output_as_refs = map_to_refs(postprocessed_output)
        call.output = postprocessed_output

        # Summary handling
        computed_summary: dict[str, Any] = {}
        if call._children:
            computed_summary = sum_dict_leaves(
                [child.summary or {} for child in call._children]
            )
        elif (
            isinstance(original_output, dict)
            and RESERVED_SUMMARY_USAGE_KEY in original_output
            and "model" in original_output
        ):
            computed_summary[RESERVED_SUMMARY_USAGE_KEY] = {}
            computed_summary[RESERVED_SUMMARY_USAGE_KEY][original_output["model"]] = {
                "requests": 1,
                **original_output[RESERVED_SUMMARY_USAGE_KEY],
            }
        elif hasattr(original_output, RESERVED_SUMMARY_USAGE_KEY) and hasattr(
            original_output, "model"
        ):
            # Handle the cases where we are emitting an object instead of a pre-serialized dict
            # In fact, this is going to become the more common case
            model = original_output.model
            usage = original_output.usage
            if isinstance(usage, pydantic.BaseModel):
                usage = usage.model_dump(exclude_unset=True)
            if isinstance(usage, dict) and isinstance(model, str):
                computed_summary[RESERVED_SUMMARY_USAGE_KEY] = {}
                computed_summary[RESERVED_SUMMARY_USAGE_KEY][model] = {
                    "requests": 1,
                    **usage,
                }

        # Create client-side rollup of status_counts_by_op
        status_counts_dict = computed_summary.setdefault(
            RESERVED_SUMMARY_STATUS_COUNTS_KEY,
            {TraceStatus.SUCCESS: 0, TraceStatus.ERROR: 0},
        )
        if exception:
            status_counts_dict[TraceStatus.ERROR] += 1
        else:
            status_counts_dict[TraceStatus.SUCCESS] += 1

        # Merge any user-provided summary values with computed values
        merged_summary = copy.deepcopy(call.summary or {})

        def _deep_update(dst: dict[str, Any], src: dict[str, Any]) -> None:
            for k, v in src.items():
                if isinstance(v, dict) and isinstance(dst.get(k), dict):
                    _deep_update(dst[k], v)
                else:
                    dst[k] = v

        _deep_update(merged_summary, computed_summary)
        call.summary = merged_summary

        # Exception Handling
        exception_str: str | None = None
        if exception:
            exception_str = exception_to_json_str(exception)
            call.exception = exception_str

        project_id = self.project_id

        # The finish handler serves as a last chance for integrations
        # to customize what gets logged for a call.
        if op is not None and op._on_finish_handler:
            op._on_finish_handler(call, original_output, exception)

        def send_end_call() -> None:
            maybe_redacted_output_as_refs = output_as_refs
            if should_redact_pii():
                from weave.utils.pii_redaction import redact_pii

                maybe_redacted_output_as_refs = redact_pii(output_as_refs)

            output_json = to_json(
                maybe_redacted_output_as_refs, project_id, self, use_dictify=False
            )

            # Capture wb_run_step_end at call end time
            wb_run_context_end = self._get_current_wb_run_context()
            current_wb_run_step_end = (
                wb_run_context_end.step if wb_run_context_end else None
            )

            call_end_req: CallEndParams = {
                "end": {
                    "project_id": project_id,
                    "id": cast(str, call.id),
                    "trace_id": call.trace_id,
                    "is_eval": is_eval_call(call),
                    "ended_at": ended_at,
                    "started_at": call.started_at,
                    "exception": exception_str,
                    "output": to_jsonable_python(output_json),
                    "summary": cast(EndSummary, to_jsonable_python(merged_summary)),
                    "wb_run_step_end": current_wb_run_step_end,
                }
            }
            validate_call_end(call_end_req)

            # WAL path: persist to disk; the sender replays to the server.
            if self._wal is not None:
                self._wal.write("call_end", call_end_req)
            else:
                self.server.call_end(call_end_req)

        # For calls_complete path (non-eager CallBatchProcessor), print the call link
        # after finish_call, when the complete call is queued to the batch processor.
        is_root_call = call.parent_id is None
        uses_calls_complete_path = isinstance(
            _get_call_processor(self.server), CallBatchProcessor
        ) and not (op is not None and op.eager_call_start)

        def on_end_complete(f: Future) -> None:
            try:
                f.result()  # Check for errors
                if (
                    is_root_call
                    and uses_calls_complete_path
                    and should_print_call_link()
                    and self._wal is None
                ):
                    print_call_link(call)
            except Exception:
                pass

        fut = self.future_executor.defer(send_end_call)
        fut.add_done_callback(on_end_complete)

        # If a turn call is finishing, reset turn context for next sibling
        if call.turn_id == call.id and call.thread_id:
            call_context.set_turn_id(None)

        call_context.pop_call(call.id)

    @trace_sentry.global_trace_sentry.watch()
    def fail_call(self, call: Call, exception: BaseException) -> None:
        """Fail a call with an exception. This is a convenience method for finish_call."""
        return self.finish_call(call, exception=exception)

    def set_wandb_run_context(self, run_id: str, step: int | None = None) -> None:
        """Override wandb run_id and step for calls created by this client.

        This allows you to associate Weave calls with a specific WandB run
        that is not bound to the global wandb.run symbol.

        Args:
            run_id: The run ID (not including entity/project prefix).
                    The client will automatically add the entity/project prefix.
            step: The step number to use for calls. If None, step will not be set.

        Examples:
            ```python
            client = weave.init("my-project")
            client.set_wandb_run_context(run_id="my-run-id", step=5)
            # Now all calls will be associated with entity/project/my-run-id at step 5

            # Or without a step
            client.set_wandb_run_context(run_id="my-run-id")
            # Calls will be associated with entity/project/my-run-id with no step
            ```
        """
        self._wandb_run_context = WandbRunContext(run_id=run_id, step=step)

    def clear_wandb_run_context(self) -> None:
        """Clear wandb run context override.

        After calling this, calls will fall back to using the global wandb.run
        (if available) for run_id and step information.

        Examples:
            ```python
            client = weave.init("my-project")
            client.set_wandb_run_context(run_id="my-run-id", step=5)
            # ... make some calls ...
            client.clear_wandb_run_context()
            # Now calls will use global wandb.run again
            ```
        """
        self._wandb_run_context = None

    def _get_current_wb_run_context(self) -> WandbRunContext | None:
        """Get the current WandB run context, checking override first then global state.

        Returns:
            WandbRunContext if a run is active (either from override or global wandb.run),
            or None if no run is active.
        """
        global_context = get_global_wb_run_context()

        # Check override first
        if self._wandb_run_context is not None:
            # Warn if there's also a global wandb.run active
            if global_context is not None:
                log_once(
                    logger.warning,
                    f"Client-level WandB run context override is active (run_id={self._wandb_run_context.run_id}), "
                    f"ignoring global wandb.run (run_id={global_context.run_id}). "
                    "This is intentional if you're explicitly associating traces with a different run.",
                )
            return self._wandb_run_context

        # Fall back to global wandb.run
        return global_context

    @trace_sentry.global_trace_sentry.watch()
    def delete_call(self, call: Call) -> None:
        self.server.calls_delete(
            {
                "project_id": self.project_id,
                "call_ids": [cast(str, call.id)],
                "wb_user_id": None,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def delete_calls(self, call_ids: list[str]) -> None:
        """Delete calls by their IDs.

        Deleting a call will also delete all of its children.

        Args:
            call_ids: A list of call IDs to delete. Ex: ["2F0193e107-8fcf-7630-b576-977cc3062e2e"]
        """
        self.server.calls_delete(
            {"project_id": self.project_id, "call_ids": call_ids, "wb_user_id": None}
        )

    @trace_sentry.global_trace_sentry.watch()
    def delete_object_version(self, object: ObjectRef) -> None:
        self.server.obj_delete(
            {
                "project_id": self.project_id,
                "object_id": object.name,
                "digests": [object.digest],
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def delete_all_object_versions(self, object_name: str) -> int:
        """Delete all versions of an object.

        Args:
            object_name: The name of the object whose versions should be deleted.

        Returns:
            The number of versions deleted.
        """
        result = self.server.obj_delete(
            {"project_id": self.project_id, "object_id": object_name, "digests": None}
        )
        return result.num_deleted

    @trace_sentry.global_trace_sentry.watch()
    def delete_object_versions(self, object_name: str, digests: list[str]) -> int:
        """Delete specific versions of an object.

        Args:
            object_name: The name of the object whose versions should be deleted.
            digests: List of digests to delete. Can include aliases like "latest" or "v0".

        Returns:
            The number of versions deleted.
        """
        result = self.server.obj_delete(
            {
                "project_id": self.project_id,
                "object_id": object_name,
                "digests": digests,
            }
        )
        return result.num_deleted

    @staticmethod
    def _resolve_obj_ref(obj_ref: ObjectRef | str) -> ObjectRef:
        """Resolve an ObjectRef or weave:/// URI string to an ObjectRef."""
        if isinstance(obj_ref, str):
            return ObjectRef.parse_uri(obj_ref)
        return obj_ref

    @trace_sentry.global_trace_sentry.watch()
    def link_prompt_to_registry(
        self,
        prompt: LinkablePrompt,
        *,
        target_path: str,
        aliases: Sequence[str] | None = None,
    ) -> LinkAssetToRegistryRes:
        """Link a published prompt version into the registry.

        Args:
            prompt: A published prompt, an `ObjectRef`, or a fully qualified
                `weave:///...` URI string.
            target_path: Registry destination path in the format
                `<registry_project>/<portfolio_name>`, for example
                `wandb-registry-prompts/my-prompt-collection`.
            aliases: Optional aliases to attach to the created registry version.

        Returns:
            LinkAssetToRegistryRes: Parsed response from the registry-link endpoint.
        """
        prompt_ref = resolve_prompt_ref(prompt)
        target = parse_registry_target_path(target_path)

        return link_asset_to_registry(
            LinkAssetToRegistryReq(
                ref=prompt_ref.uri,
                target=LinkAssetToRegistryTarget(
                    portfolio_name=target.portfolio_name,
                    entity_name=self.entity,
                    project_name=target.registry_project,
                ),
                aliases=list(aliases or []),
            )
        )

    @trace_sentry.global_trace_sentry.watch()
    def add_tags(self, obj_ref: ObjectRef | str, tags: list[str]) -> None:
        """Add tags to an object version.

        Args:
            obj_ref: Reference to the object version, either an ObjectRef
                or a weave:/// URI string.
            tags: List of tag strings to add.
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        self.server.obj_add_tags(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "digest": obj_ref.digest,
                "tags": tags,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def remove_tags(self, obj_ref: ObjectRef | str, tags: list[str]) -> None:
        """Remove tags from an object version.

        Args:
            obj_ref: Reference to the object version, either an ObjectRef
                or a weave:/// URI string.
            tags: List of tag strings to remove.
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        self.server.obj_remove_tags(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "digest": obj_ref.digest,
                "tags": tags,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_tags(self, obj_ref: ObjectRef | str) -> list[str]:
        """Get tags for an object version.

        Args:
            obj_ref: Reference to the object version, either an ObjectRef
                or a weave:/// URI string.

        Returns:
            List of tag strings. Returns empty list if the object version
            has no tags.
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        res = retry_on_not_found(self.server.obj_read)(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "digest": obj_ref.digest,
                "metadata_only": False,
                "include_tags_and_aliases": True,
            }
        )
        return res.obj.tags or []

    @trace_sentry.global_trace_sentry.watch()
    def get_tags_and_aliases(
        self, obj_ref: ObjectRef | str
    ) -> tuple[list[str], list[str]]:
        """Get both tags and aliases for an object version in a single call.

        Args:
            obj_ref: Reference to the object version, either an ObjectRef
                or a weave:/// URI string.

        Returns:
            A tuple of (tags, aliases). Each is a list of strings.
            Returns empty lists if the object version has no tags or aliases.
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        res = retry_on_not_found(self.server.obj_read)(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "digest": obj_ref.digest,
                "metadata_only": False,
                "include_tags_and_aliases": True,
            }
        )
        return (res.obj.tags or [], res.obj.aliases or [])

    @trace_sentry.global_trace_sentry.watch()
    def set_aliases(self, obj_ref: ObjectRef | str, alias: str | list[str]) -> None:
        """Set one or more aliases for an object version.

        Args:
            obj_ref: Reference to the object version, either an ObjectRef
                or a weave:/// URI string.
            alias: An alias name or list of alias names to set (e.g., "production").
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        aliases = [alias] if isinstance(alias, str) else alias
        if not aliases:
            return
        self.server.obj_set_aliases(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "digest": obj_ref.digest,
                "aliases": aliases,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def remove_aliases(self, obj_ref: ObjectRef | str, alias: str | list[str]) -> None:
        """Remove one or more aliases from an object.

        Args:
            obj_ref: Reference to the object, either an ObjectRef
                or a weave:/// URI string (digest is not used since aliases are object-scoped).
            alias: An alias name or list of alias names to remove.
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        aliases = [alias] if isinstance(alias, str) else alias
        if not aliases:
            return
        self.server.obj_remove_aliases(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "aliases": aliases,
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def get_aliases(self, obj_ref: ObjectRef | str) -> list[str]:
        """Get aliases for an object version.

        Args:
            obj_ref: Reference to the object version, either an ObjectRef
                or a weave:/// URI string.

        Returns:
            List of alias strings. Includes the virtual "latest" alias
            if the object version is the latest.
        """
        obj_ref = self._resolve_obj_ref(obj_ref)
        res = retry_on_not_found(self.server.obj_read)(
            {
                "project_id": self.project_id,
                "object_id": obj_ref.name,
                "digest": obj_ref.digest,
                "metadata_only": False,
                "include_tags_and_aliases": True,
            }
        )
        return res.obj.aliases or []

    @trace_sentry.global_trace_sentry.watch()
    def list_tags(self) -> list[str]:
        """List all distinct tags in the project.

        Returns:
            List of all tag strings in the project.
        """
        res = self.server.tags_list({"project_id": self.project_id})
        return res.tags

    @trace_sentry.global_trace_sentry.watch()
    def list_aliases(self) -> list[str]:
        """List all distinct aliases in the project.

        Returns:
            List of all alias strings in the project.
        """
        res = self.server.aliases_list({"project_id": self.project_id})
        return res.aliases

    @trace_sentry.global_trace_sentry.watch()
    def delete_op_version(self, op: OpRef) -> None:
        self.server.obj_delete(
            {
                "project_id": self.project_id,
                "object_id": op.name,
                "digests": [op.digest],
            }
        )

    @trace_sentry.global_trace_sentry.watch()
    def delete_all_op_versions(self, op_name: str) -> int:
        """Delete all versions of an op.

        Args:
            op_name: The name of the op whose versions should be deleted.

        Returns:
            The number of versions deleted.
        """
        result = self.server.obj_delete(
            {"project_id": self.project_id, "object_id": op_name, "digests": None}
        )
        return result.num_deleted

    def get_feedback(
        self,
        query: Mapping[str, Any] | str | None = None,
        *,
        reaction: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> FeedbackQuery:
        """Query project for feedback.

        Examples:
            ```python
            # Fetch a specific feedback object.
            # Note that this still returns a collection, which is expected
            # to contain zero or one item(s).
            client.get_feedback("1B4082A3-4EDA-4BEB-BFEB-2D16ED59AA07")

            # Find all feedback objects with a specific reaction.
            client.get_feedback(reaction="👍", limit=10)

            # Find all feedback objects with a specific feedback type with
            # mongo-style query.
            query = {
                "$expr": {
                    "$eq": [
                        {"$getField": "feedback_type"},
                        {"$literal": "wandb.reaction.1"},
                    ],
                }
            }
            client.get_feedback(query=query)
            ```

        Args:
            query: A mongo-style query expression. For convenience, also accepts a feedback UUID string.
            reaction: For convenience, filter by a particular reaction emoji.
            offset: The offset to start fetching feedback objects from.
            limit: The maximum number of feedback objects to fetch.

        Returns:
            A FeedbackQuery object.
        """
        expr: dict[str, Any] = {
            "$eq": [
                {"$literal": "1"},
                {"$literal": "1"},
            ],
        }
        if isinstance(query, str):
            expr = {
                "$eq": [
                    {"$getField": "id"},
                    {"$literal": query},
                ],
            }
        elif query is not None:
            expr = cast_to_query(query)["$expr"]

        if reaction:
            expr = {
                "$and": [
                    expr,
                    {
                        "$eq": [
                            {"$getField": "feedback_type"},
                            {"$literal": "wandb.reaction.1"},
                        ],
                    },
                    {
                        "$eq": [
                            {"$getField": "payload.emoji"},
                            {"$literal": reaction},
                        ],
                    },
                ]
            }
        rewritten_query = {"$expr": expr}

        return FeedbackQuery(
            entity=self.entity,
            project=self.project,
            query=rewritten_query,
            offset=offset,
            limit=limit,
            show_refs=True,
        )

    def get_agent_span_feedback(self, span_id: str) -> RefFeedbackQuery:
        """Feedback interface for an agent span (one message in the Agent view).

        Examples:
            ```python
            fb = client.get_agent_span_feedback("<span_id>")
            fb.add_reaction("👍")
            fb.add_note("Great answer")
            ```
        """
        ref = AgentSpanRef(entity=self.entity, project=self.project, span_id=span_id)
        return RefFeedbackQuery(ref.uri)

    def get_agent_turn_feedback(self, trace_id: str) -> RefFeedbackQuery:
        """Feedback interface for an agent turn (one user->agent exchange).

        Examples:
            ```python
            fb = client.get_agent_turn_feedback("<trace_id>")
            fb.add_reaction("👍")
            ```
        """
        ref = AgentTurnRef(entity=self.entity, project=self.project, trace_id=trace_id)
        return RefFeedbackQuery(ref.uri)

    def get_agent_conversation_feedback(self, conversation_id: str) -> RefFeedbackQuery:
        """Feedback interface for an agent conversation (a session of turns).

        Examples:
            ```python
            fb = client.get_agent_conversation_feedback("<conversation_id>")
            fb.add_reaction("👍")
            ```
        """
        ref = AgentConversationRef(
            entity=self.entity, project=self.project, conversation_id=conversation_id
        )
        return RefFeedbackQuery(ref.uri)

    def add_cost(
        self,
        llm_id: str,
        prompt_token_cost: float,
        completion_token_cost: float,
        effective_date: datetime.datetime | None = None,
        prompt_token_cost_unit: str | None = "USD",
        completion_token_cost_unit: str | None = "USD",
        provider_id: str | None = "default",
        cache_read_input_token_cost: float = 0,
        cache_creation_input_token_cost: float = 0,
    ) -> CostCreateResponse:
        """Add a cost to the current project.

        Examples:
            ```python
            client.add_cost(llm_id="my_expensive_custom_model", prompt_token_cost=1, completion_token_cost=2)
            client.add_cost(llm_id="my_expensive_custom_model", prompt_token_cost=500, completion_token_cost=1000, effective_date=datetime(1998, 10, 3))
            ```

        Args:
            llm_id: The ID of the LLM. eg "gpt-4o-mini-2024-07-18"
            prompt_token_cost: The cost per prompt token. eg .0005
            completion_token_cost: The cost per completion token. eg .0015
            effective_date: Defaults to the current date. A datetime.datetime object.
            provider_id: The provider of the LLM. Defaults to "default". eg "openai"
            prompt_token_cost_unit: The unit of the cost for the prompt tokens. Defaults to "USD". (Currently unused, will be used in the future to specify the currency type for the cost eg "tokens" or "time")
            completion_token_cost_unit: The unit of the cost for the completion tokens. Defaults to "USD". (Currently unused, will be used in the future to specify the currency type for the cost eg "tokens" or "time")
            cache_read_input_token_cost: The cost per cache-read input token. Defaults to 0.
            cache_creation_input_token_cost: The cost per cache-creation input token. Defaults to 0.

        Returns:
            A CostCreateResponse object.
            Which has one field called ids, a list of two-item lists.
            Each list holds the llm_id and the id of the created cost object.
        """
        if effective_date is None:
            effective_date = datetime.datetime.now(datetime.timezone.utc)
        cost: cost_create_params.Costs = {
            "prompt_token_cost": float(prompt_token_cost),
            "completion_token_cost": float(completion_token_cost),
            "cache_read_input_token_cost": float(cache_read_input_token_cost),
            "cache_creation_input_token_cost": float(cache_creation_input_token_cost),
            "prompt_token_cost_unit": prompt_token_cost_unit,
            "completion_token_cost_unit": completion_token_cost_unit,
            "effective_date": effective_date,
            "provider_id": provider_id,
        }
        return self.server.cost_create(
            {"project_id": self.project_id, "costs": {llm_id: cost}, "wb_user_id": None}
        )

    def purge_costs(self, ids: list[str] | str) -> None:
        """Purge costs from the current project.

        Examples:
            ```python
            client.purge_costs([ids])
            client.purge_costs(ids)
            ```

        Args:
            ids: The cost IDs to purge. Can be a single ID or a list of IDs.
        """
        if isinstance(ids, str):
            ids = [ids]
        expr = {
            "$in": [
                {"$getField": "id"},
                [{"$literal": id} for id in ids],
            ]
        }
        self.server.cost_purge(
            {
                "project_id": self.project_id,
                "query": cast(cost_purge_params.Query, {"$expr": expr}),
            }
        )

    def query_costs(
        self,
        query: Mapping[str, Any] | str | None = None,
        llm_ids: list[str] | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> list[cost_query_response.Result]:
        """Query project for costs.

        Examples:
            ```python
            # Fetch a specific cost object.
            # Note that this still returns a collection, which is expected
            # to contain zero or one item(s).
            client.query_costs("1B4082A3-4EDA-4BEB-BFEB-2D16ED59AA07")

            # Find all cost objects with a specific reaction.
            client.query_costs(llm_ids=["gpt-4o-mini-2024-07-18"], limit=10)
            ```

        Args:
            query: A mongo-style query expression. For convenience, also accepts a cost UUID string.
            llm_ids: For convenience, filter for a set of llm_ids.
            offset: The offset to start fetching cost objects from.
            limit: The maximum number of cost objects to fetch.

        Returns:
            A CostQuery object.
        """
        expr: dict[str, Any] = {
            "$eq": [
                {"$literal": "1"},
                {"$literal": "1"},
            ],
        }
        if isinstance(query, str):
            expr = {
                "$eq": [
                    {"$getField": "id"},
                    {"$literal": query},
                ],
            }
        elif query is not None:
            expr = cast_to_query(query)["$expr"]

        if llm_ids:
            expr = {
                "$and": [
                    expr,
                    {
                        "$in": [
                            {"$getField": "llm_id"},
                            [{"$literal": llm_id} for llm_id in llm_ids],
                        ],
                    },
                ]
            }
        res = self.server.cost_query(
            {
                "project_id": self.project_id,
                "fields": None,
                "query": cast(cost_query_params.Query, {"$expr": expr}),
                "sort_by": None,
                "limit": limit,
                "offset": offset,
            }
        )
        return res.results

    @trace_sentry.global_trace_sentry.watch()
    def _send_score_call(
        self,
        predict_call: Call,
        score_call: Call,
        scorer_object_ref: ObjectRef | None = None,
    ) -> Future[str]:
        """(Private) Adds a score to a call. This is particularly useful
        for adding evaluation metrics to a call.
        """

        def send_score_call() -> str:
            call_ref = get_ref(predict_call)
            if call_ref is None:
                raise ValueError("Predict call must have a ref")
            weave_ref_uri = call_ref.uri
            scorer_call_ref = get_ref(score_call)
            if scorer_call_ref is None:
                raise ValueError("Score call must have a ref")
            scorer_call_ref_uri = scorer_call_ref.uri

            # If scorer_object_ref is provided, it is used as the runnable_ref_uri
            # Otherwise, we use the op_name from the score_call. This should happen
            # when there is a Scorer subclass that is the source of the score call.
            scorer_object_ref_uri = scorer_object_ref.uri if scorer_object_ref else None
            runnable_ref_uri = scorer_object_ref_uri or score_call.op_name
            score_results = score_call.output

            return self._add_runnable_feedback(
                weave_ref_uri=weave_ref_uri,
                output=score_results,
                call_ref_uri=scorer_call_ref_uri,
                runnable_ref_uri=runnable_ref_uri,
            )

        return self.future_executor.defer(send_score_call)

    @trace_sentry.global_trace_sentry.watch()
    def _add_runnable_feedback(
        self,
        *,
        weave_ref_uri: str,
        output: Any,
        call_ref_uri: str,
        runnable_ref_uri: str,
        # , supervision: dict
    ) -> str:
        """(Private) Low-level, non object-oriented method for adding a score to a call.

        Outstanding questions:
        - Should we somehow include supervision (ie. the ground truth) in the payload?
        """
        # Parse the refs (acts as validation)
        call_ref = CallRef.parse_uri(weave_ref_uri)  # noqa: RUF100
        scorer_call_ref = CallRef.parse_uri(call_ref_uri)  # # noqa: RUF100
        runnable_ref = Ref.parse_uri(runnable_ref_uri)
        if not isinstance(runnable_ref, (OpRef, ObjectRef)):
            raise TypeError(f"Invalid scorer op ref: {runnable_ref_uri}")

        # Prepare the result payload - we purposely do not map to refs here
        # because we prefer to have the raw data.
        results_json = to_json(output, self.project_id, self)

        # # Prepare the supervision payload

        payload = {
            "output": results_json,
        }

        freq = feedback_create_params(
            project_id=self.project_id,
            weave_ref=weave_ref_uri,
            feedback_type=RUNNABLE_FEEDBACK_TYPE_PREFIX + "." + runnable_ref.name,
            payload=payload,
            runnable_ref=runnable_ref_uri,
            call_ref=call_ref_uri,
        )
        response = self.server.feedback_create(freq)

        return response.id

    ################# Object Saving ##################
    # `_save_object` is the top level entry point for saving data to the weave server.
    # `_save_nested_objects` is a recursive method to dispatch saving of nested objects.
    #  it is called by `_save_object` above, as well as `create_call` and `finish_call`
    #  since we don't save the entire dictionary, but rather want to save any nested objects
    # `_save_object_basic` is the lowest level object saving logic which:
    #  - serializes the object to json
    #  - calls the server to save the object
    #  - creates an ObjectRef and attaches it to the object
    # `_save_op` and `_save_table` are the sister functions to `_save_object_basic`
    #  but for Ops and Tables respectively.

    @trace_sentry.global_trace_sentry.watch()
    def _save_object(self, val: Any, name: str, branch: str = "latest") -> ObjectRef:
        """Save an object to the weave server and return it's Ref. This is the top
        level entry point for saving any data to the weave server. Importantly, it
        will also save all children objects that are "Refable".

        Args:
            val: The object to save.
            name: The name to save the object under.
            branch: The branch to save the object under. Defaults to "latest".

        Returns:
            An ObjectRef to the saved object.
        """
        if isinstance(val, WeaveTable):
            # TODO: Probably should error here
            pass

        # If it's an Op, use the Op saving logic
        if is_op(val):
            # TODO: Probably should call _save_op directly here (or error)
            pass

        # Step 1: Recursively save all nested objects
        self._save_nested_objects(val, name=name)

        # Step 2: Save the object itself
        return self._save_object_basic(val, name, branch)

    @trace_sentry.global_trace_sentry.watch()
    def _save_nested_objects(self, obj: Any, name: str | None = None) -> Any:
        """Recursively visits all values, ensuring that any "Refable" objects are
        saved and reffed.
        As of this writing, the only "Refable" objects are instances of:
        - weave.flow.obj.Object
        - weave.trace.op.Op
        - weave.trace.Table
        - weave.trace.vals.WeaveTable
        This procedure is a bit complicated, so it is worth making the details explicit:
        1. If the `obj` value already has a `ref`:
            - If the ref is to the current project, do nothing.
            - If the ref is to a different project, remove it. (to avoid cross-project references)
        2. If the `obj` value can be "reffed" (according to one of the above cases), invoke
            the appropriate "save" function for that type of object, and attach the ref result to `obj`.
            - `_save_object_basic` (for `weave.flow.obj.Object` instances)
            - `_save_op` (for `weave.trace.op.Op` instances)
            - `_save_table` (for `weave.trace.Table` and `weave.trace.vals.WeaveTable` instances)
        3. Otherwise, traverse all values within `obj` recursively, applying the above logic to each value.
        Important notes to developers: This method does not return anything - it _mutates_ the
        values that it traverses (specifically, it attaches `ref` values to them).

        Important: This method calls low level save methods directly - causing network events. Until
        these are backgrounded, they should not be invoked from inside a critical path.
        """
        # Base case: if the object is already refed
        #  - if the ref is to a different project, remove it
        #  - if the ref is to the current project, do nothing
        if (ref := get_ref(obj)) is not None:
            if ALLOW_MIXED_PROJECT_REFS:
                return
            # Check if existing ref is to current project, if not,
            # remove the ref and recreate it in the current project
            if ref.project == self.project:
                return
            remove_ref(obj)
        # Must defer import here to avoid circular import
        from weave.object.obj import Object

        # Case 1: Object:
        # Here we recurse into each of the properties of the object
        # and save them, and then save the object itself.
        if isinstance(obj, Object):
            obj_rec = pydantic_object_record(obj)
            for v in obj_rec.__dict__.values():
                self._save_nested_objects(v)
            ref = self._save_object_basic(obj_rec, name or get_obj_name(obj_rec))
            # Personally, i think we should be passing `obj` into _save_object_basic,
            # and letting `to_json` handle converting the pydantic object into a jsonable object
            # but that might have unintended consequences. As a result, we break the
            # typical pattern and explicitly set the ref here.
            set_ref(obj, ref)
            # _save_object_basic cleaned up obj_rec; same ref now lives on obj.
            if isinstance(ref._digest, Future):
                clear_refs_on_failure(ref._digest, lambda: remove_ref(obj))

        # Case 2: Op:
        # Here we save the op itself.
        elif is_op(obj):
            # Ref is attached in here
            self._save_op(obj)

        # Case 3: Table
        elif isinstance(obj, Table):
            self._save_table(obj)

        # Case 4: WeaveTable
        elif isinstance(obj, WeaveTable):
            self._save_table(obj)

        # Special case: Custom recursive handling for WeaveObject with rows
        # TODO: Kinda hacky way to dispatching Dataset with rows: Table
        elif isinstance(obj, WeaveObject) and hasattr(obj, "rows"):
            self._save_nested_objects(obj.rows)

        # Recursive traversal of other pydantic objects
        elif isinstance(obj, pydantic.BaseModel):
            obj_rec = pydantic_object_record(obj)
            for v in obj_rec.__dict__.values():
                self._save_nested_objects(v)

        # Recursive traversal of other dataclasses
        elif dataclasses.is_dataclass(obj) and not isinstance(obj, Ref):
            obj_rec = dataclass_object_record(obj)
            for v in obj_rec.__dict__.values():
                self._save_nested_objects(v)

        # Recursive traversal of python structures
        elif isinstance_namedtuple(obj):
            for v in obj._asdict().values():
                self._save_nested_objects(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                self._save_nested_objects(v)
        elif isinstance(obj, dict):
            for v in obj.values():
                self._save_nested_objects(v)

    def _warm_project_id_resolver(self) -> None:
        """Pre-populate the resolver cache for the current project.

        Called at init and when the feature flag is toggled.
        get_internal_project_id returns None immediately when the feature
        flag is off (the default).  When on, it makes one projects_info
        RPC, amortized over the session.

        Graceful degradation: if the server doesn't support projects_info,
        the resolver catches AttributeError and permanently disables itself.
        Transient errors return None without caching so the next access
        retries.  In all failure cases _should_compute_client_digests()
        returns False and the client silently falls back to server-computed
        digests.
        """
        self.project_id_resolver.get_internal_project_id(self.project_id)

    def _handle_digest_mismatch(self, e: Exception, label: str) -> None:
        """If *e* is a digest-mismatch error, disable client-side digests.

        Raises the original exception if it is NOT a digest mismatch
        (e.g. an HTTP error with a non-409 status code).
        """
        # DigestMismatchError: raised directly by in-process servers (ClickHouse).
        is_local_mismatch = isinstance(e, DigestMismatchError)
        # HTTP 409 from the remote client: the server rejected expected_digest.
        response = _http_response(e)
        is_remote_mismatch = response is not None and response.status_code == 409
        is_mismatch = is_local_mismatch or is_remote_mismatch
        if is_mismatch:
            self.project_id_resolver.disable_after_validation_error(e, label)
            return
        raise e

    def _should_compute_client_digests(self) -> bool:
        """Return True if the client should compute digests locally."""
        if not settings.should_enable_client_side_digests():
            return False
        # The resolver is disabled when the server doesn't support
        # projects_info (e.g. old server versions) or after a digest
        # mismatch forced a fallback to server-computed digests.
        if self.project_id_resolver.is_disabled:
            return False
        return True

    def _convert_refs_to_internal(self, json_val: Any) -> Any:
        """Convert external weave:/// refs to weave-trace-internal:/// refs.

        The server stores refs using internal project IDs.  To compute a digest
        that matches what the server will compute, the client must first convert
        its external-format refs (weave:///entity/project/...) to the internal
        format (weave-trace-internal:///internal_project_id/...).

        Uses the same ``universal_ext_to_int_ref_converter`` that the server's
        ExternalToInternalTraceServerAdapter uses, so the two always agree.

        Raises:
            NoInternalProjectIDError: No cached internal project ID is available.
            CrossProjectRefError: The value contains cross-project refs that
                cannot be resolved without a server round-trip.
        """
        project_id = self.project_id
        internal_project_id = self.project_id_resolver.get_internal_project_id(
            project_id
        )
        if internal_project_id is None:
            raise NoInternalProjectIDError(
                "No internal project ID available; cannot convert refs for digest"
            )

        def ext_to_int(ext_project_id: str) -> str:
            if ext_project_id == project_id:
                return internal_project_id
            raise CrossProjectRefError(
                f"Cannot resolve cross-project ref for '{ext_project_id}'; "
                "skipping client-side digest computation"
            )

        return universal_ext_to_int_ref_converter(json_val, ext_to_int)

    @trace_sentry.global_trace_sentry.watch()
    def _save_object_basic(
        self, val: Any, name: str | None = None, branch: str = "latest"
    ) -> ObjectRef:
        """Directly saves an object to the weave server and attach
        the ref to the object. This is the lowest level object saving logic.
        """
        orig_val = val

        # The WeaveTable case is special because object saving happens inside
        # _save_object_nested and it has a special table_ref -- skip it here.
        if getattr(val, "_is_dirty", False) and not isinstance(val, WeaveTable):
            val.ref = None

        val = map_to_refs(val)
        if isinstance(val, ObjectRef):
            if ALLOW_MIXED_PROJECT_REFS:
                return val
            # Check if existing ref is to current project, if not,
            # remove the ref and recreate it in the current project
            if val.project == self.project and val.entity == self.entity:
                return val
            val = orig_val

        if name is None:
            serializer = get_serializer_for_obj(val)
            if serializer:
                name = serializer.id()

        if name is None:
            raise ValueError("Name must be provided for object saving")

        original_name = name
        name = sanitize_object_name(name)
        _warn_if_object_name_truncated(original_name, name)

        compute_digests = self._should_compute_client_digests()

        def send_obj_create() -> ObjectCreateResponse:
            # `to_json` is mostly fast, except for CustomWeaveTypes
            # which incur network costs to serialize the payload
            json_val = to_json(val, self.project_id, self)

            # Fast path: compute the digest client-side so the server can
            # validate it via expected_digest instead of the client waiting
            # for the server-computed digest in the response.
            expected_digest = None
            if compute_digests:
                try:
                    json_val_internal = self._convert_refs_to_internal(json_val)
                    expected_digest = compute_object_digest(json_val_internal)
                except (
                    NoInternalProjectIDError,
                    CrossProjectRefError,
                    InvalidExternalRef,
                ) as e:
                    logger.debug("Skipping client-side digest for obj %r: %s", name, e)

            # WAL path: persist to disk; the background sender will replay
            # to the server asynchronously.  Compute digest locally using
            # internal refs so it matches the server-computed digest.
            if self._wal is not None:
                if expected_digest is not None:
                    local_digest = expected_digest
                else:
                    try:
                        internal_val = self._convert_refs_to_internal(json_val)
                        local_digest = compute_object_digest(internal_val)
                    except (
                        NoInternalProjectIDError,
                        CrossProjectRefError,
                        InvalidExternalRef,
                    ):
                        local_digest = compute_object_digest(json_val)
                req: ObjectCreateParams = {
                    "obj": {
                        "project_id": self.entity + "/" + self.project,
                        "object_id": name,
                        "val": to_jsonable_with_json_keys(json_val),
                        "builtin_object_class": None,
                        "expected_digest": None,
                        "wb_user_id": None,
                    }
                }
                self._wal.write("obj_create", req)
                return ObjectCreateResponse(digest=local_digest)

            # Standard path: send directly to the trace server and get
            # back a server-computed digest.
            req = {
                "obj": {
                    "project_id": self.entity + "/" + self.project,
                    "object_id": name,
                    "val": to_jsonable_with_json_keys(json_val),
                    "builtin_object_class": None,
                    "expected_digest": expected_digest,
                    "wb_user_id": None,
                }
            }
            try:
                return self.server.obj_create(req)
            except Exception as e:
                if (
                    expected_digest is None
                    or not ProjectIdResolver.is_digest_validation_error(e)
                ):
                    raise
                self._handle_digest_mismatch(
                    e, f"weave:///{self.entity}/{self.project}/object/{name}"
                )
                req["obj"]["expected_digest"] = None
                return self.server.obj_create(req)

        res_future: Future[ObjectCreateResponse] = self.future_executor.defer(
            send_obj_create
        )
        digest_future: Future[str] = self.future_executor.then(
            [res_future], lambda res: res[0].digest
        )

        ref: Ref
        if is_op(orig_val):
            ref = OpRef(self.entity, self.project, name, digest_future)
        else:
            ref = ObjectRef(self.entity, self.project, name, digest_future)

        try:
            set_ref(orig_val, ref)
        except ValueError:
            # Primitives without __dict__ can't hold a ref; that's fine.
            pass

        clear_refs_on_failure(digest_future, lambda: remove_ref(orig_val))

        return ref

    @trace_sentry.global_trace_sentry.watch()
    def _save_op(self, op: Op, name: str | None = None) -> ObjectRef:
        """Saves an Op to the weave server and returns the Ref. This is the sister
        function to _save_object_basic, but for Ops.
        """
        if name is None:
            name = op.name

        return self._save_object_basic(op, name)

    def _send_table_create(self, rows: list[Any]) -> TableCreateResponse:
        compute_digests = self._should_compute_client_digests()
        json_rows = to_json(rows, self.project_id, self)

        expected_digest = None
        if compute_digests:
            try:
                json_rows_internal = self._convert_refs_to_internal(json_rows)
                row_digests = [compute_row_digest(row) for row in json_rows_internal]
                expected_digest = compute_table_digest(row_digests)
            except (
                NoInternalProjectIDError,
                CrossProjectRefError,
                InvalidExternalRef,
            ) as e:
                logger.debug("Skipping client-side digest for table: %s", e)

        # WAL path: persist to disk; digest computed locally.
        if self._wal is not None:
            row_digests = [compute_row_digest(row) for row in json_rows]
            local_digest = expected_digest or compute_table_digest(row_digests)
            req: TableCreateParams = {
                "table": {
                    "project_id": self.project_id,
                    "rows": to_jsonable_with_json_keys(json_rows),
                    "expected_digest": None,
                }
            }
            self._wal.write("table_create", req)
            return TableCreateResponse(digest=local_digest, row_digests=row_digests)

        # Standard path: send directly to the trace server.
        req = {
            "table": {
                "project_id": self.project_id,
                "rows": json_rows,
                "expected_digest": expected_digest,
            }
        }
        try:
            return self.server.table_create(req)
        except Exception as e:
            if (
                expected_digest is None
                or not ProjectIdResolver.is_digest_validation_error(e)
            ):
                raise
            self._handle_digest_mismatch(e, f"table in {self.project_id}")
            req["table"]["expected_digest"] = None
            return self.server.table_create(req)

    @trace_sentry.global_trace_sentry.watch()
    def _save_table(self, table: Table | WeaveTable) -> TableRef:
        """Saves a Table to the weave server and returns the TableRef.
        This is the sister function to _save_object_basic but for Tables.

        Uses chunking and parallel uploads for large tables, with fallback to
        incremental table_update pattern if table_create_from_digests is not available.
        """
        # Skip saving the table if it is already persisted.
        if isinstance(table, WeaveTable) and table.table_ref is not None:
            return table.table_ref

        chunking_config = self._should_use_chunking(table)
        if not chunking_config.use_chunking:
            # Simple case: defer the entire serialization and upload
            res_future: Future[TableCreateResponse] = self.future_executor.defer(
                lambda: self._send_table_create(list(table.rows))
            )
        elif chunking_config.use_parallel_chunks:
            # Need to chunk up, use parallelism
            res_future = self._create_table_with_parallel_chunks(table)
        else:
            # Legacy method for large tables and old servers
            res_future = self._create_table_with_incremental_updates(table)

        digest_future: Future[str] = self.future_executor.then(
            [res_future], lambda res: res[0].digest
        )
        row_digests_future: Future[list[str]] = self.future_executor.then(
            [res_future], lambda res: res[0].row_digests or []
        )

        table_ref = TableRef(
            self.entity, self.project, digest_future, row_digests_future
        )

        table.ref = table_ref

        if isinstance(table, WeaveTable):
            table.table_ref = table_ref

        def _clear_table_refs() -> None:
            table.ref = None
            if isinstance(table, WeaveTable):
                table.table_ref = None

        clear_refs_on_failure(digest_future, _clear_table_refs)

        return table_ref

    def _should_use_chunking(self, table: Table | WeaveTable) -> ChunkingConfig:
        """Determine if we should use chunking and parallel chunks for a table."""
        # WAL path writes the full table to disk as a single record.
        # Chunking requires follow-up server calls (table_create_from_digests,
        # table_update) that reference data the server hasn't received yet.
        if self._wal is not None:
            return ChunkingConfig(use_chunking=False, use_parallel_chunks=False)

        remote_request_bytes_limit = getattr(
            self.server, "remote_request_bytes_limit", REMOTE_REQUEST_BYTES_LIMIT
        )

        # Primary heuristic: row count
        use_chunking = len(table.rows) > ROW_COUNT_CHUNKING_THRESHOLD
        # Secondary heuristic: basic size estimation for smaller tables
        if not use_chunking and len(table.rows) > 0:
            # Simple size estimation without full serialization
            sample_row_size = len(str(table.rows[0]).encode("utf-8"))
            estimated_bytes = sample_row_size * len(table.rows) * 2
            use_chunking = estimated_bytes > remote_request_bytes_limit

        # Determine parallel vs incremental chunking
        use_parallel_chunks = False
        if use_chunking and should_use_parallel_table_upload():
            test_req: TableCreateFromDigestsParams = {
                "project_id": self.project_id,
                "row_digests": [],
                "expected_digest": None,
            }

            use_parallel_chunks = check_endpoint_exists(
                self.server.table_create_from_digests,
                test_req,
                "table_create_from_digests",
            )

        return ChunkingConfig(
            use_chunking=use_chunking, use_parallel_chunks=use_parallel_chunks
        )

    def _create_table_with_parallel_chunks(
        self, table: Table | WeaveTable
    ) -> Future[TableCreateResponse]:
        """Execute the actual parallel chunk upload."""
        # Create chunks from raw table data (not serialized yet)
        chunk_manager = TableChunkManager()
        raw_chunks: list[list[Any]] = chunk_manager.create_chunks(table.rows)

        # Create chunks in parallel using future_executor - defer serialization
        chunk_futures = []
        for raw_chunk in raw_chunks:

            def make_chunk_task(chunk: list[Any]) -> Callable[[], TableCreateResponse]:
                def chunk_task() -> TableCreateResponse:
                    return self._send_table_create(chunk)

                return chunk_task

            chunk_future = self.future_executor.defer(make_chunk_task(raw_chunk))
            chunk_futures.append(chunk_future)

        # Chain the operations using future_executor.then
        def combine_chunks_and_create_table(
            chunk_results: list[TableCreateResponse],
        ) -> TableCreateResponse:
            all_row_digests = []
            for chunk_result in chunk_results:
                all_row_digests.extend(chunk_result.row_digests or [])

            # Create final table from digests
            expected_digest = None
            if self._should_compute_client_digests():
                expected_digest = compute_table_digest(all_row_digests)
            create_req: TableCreateFromDigestsParams = {
                "project_id": self.project_id,
                "row_digests": all_row_digests,
                "expected_digest": expected_digest,
            }
            try:
                create_res = self.server.table_create_from_digests(create_req)
            except Exception as e:
                if (
                    expected_digest is None
                    or not ProjectIdResolver.is_digest_validation_error(e)
                ):
                    raise
                self._handle_digest_mismatch(e, "table_create_from_digests")
                create_req["expected_digest"] = None
                create_res = self.server.table_create_from_digests(create_req)

            return TableCreateResponse(
                digest=create_res.digest,
                row_digests=all_row_digests,
            )

        # Return a future that will complete when all chunks are done and combined
        return self.future_executor.then(chunk_futures, combine_chunks_and_create_table)

    def _create_table_with_incremental_updates(
        self, table: Table | WeaveTable
    ) -> Future[TableCreateResponse]:
        """Create table using incremental table_update pattern (fallback)."""
        # Create chunks from raw table data (not serialized yet)
        chunk_manager = TableChunkManager()
        raw_chunks: list[list[Any]] = chunk_manager.create_chunks(table.rows)
        if not raw_chunks:
            return self.future_executor.defer(lambda: self._send_table_create([]))

        # Create first chunk as the base table - defer serialization
        first_raw_chunk = raw_chunks[0]

        def create_first_chunk() -> TableCreateResponse:
            serialized_rows = to_json(first_raw_chunk, self.project_id, self)
            return self._send_table_create(serialized_rows)

        base_future = self.future_executor.defer(create_first_chunk)

        # Chain the incremental updates sequentially
        def process_remaining_chunks(
            base_results: list[TableCreateResponse],
        ) -> TableCreateResponse:
            base_result = base_results[0]
            current_digest = base_result.digest
            all_row_digests = list(base_result.row_digests or [])

            # Process remaining chunks sequentially (each depends on previous)
            for raw_chunk in raw_chunks[1:]:
                # Serialize each chunk separately to avoid recursion
                serialized_chunk = to_json(raw_chunk, self.project_id, self)
                update_req: TableUpdateParams = {
                    "project_id": self.project_id,
                    "base_digest": current_digest,
                    "updates": [{"append": {"row": row}} for row in serialized_chunk],
                }
                update_result = self.server.table_update(update_req)
                current_digest = update_result.digest
                all_row_digests.extend(update_result.updated_row_digests or [])

            return TableCreateResponse(
                digest=current_digest,
                row_digests=all_row_digests,
            )

        # Chain the sequential processing after the base table is created
        return self.future_executor.then([base_future], process_remaining_chunks)

    def _append_to_table(self, table_digest: str, rows: list[dict]) -> WeaveTable:
        table_update_req: TableUpdateParams = {
            "project_id": self.project_id,
            "base_digest": table_digest,
            "updates": [{"append": {"row": row}} for row in rows],
        }
        res = self.server.table_update(table_update_req)
        return WeaveTable(
            table_ref=TableRef(
                entity=self.entity,
                project=self.project,
                _digest=res.digest,
            ),
            server=self.server,
        )

    ################ Internal Helpers ################

    def _ref_is_own(self, ref: Ref) -> bool:
        return isinstance(ref, Ref)

    @property
    def project_id(self) -> str:
        return f"{self.entity}/{self.project}"

    @trace_sentry.global_trace_sentry.watch()
    def _op_calls(self, op: Op) -> CallsIter:
        op_ref = get_ref(op)
        if op_ref is None:
            raise ValueError(f"Can't get runs for unpublished op: {op}")
        return self.get_calls(filter={"op_names": [op_ref.uri]})

    @trace_sentry.global_trace_sentry.watch()
    def _objects(
        self, filter: object_query_params.Filter | None = None
    ) -> list[object_query_response.Obj]:
        # Every filter key, null when unset.
        query_filter: object_query_params.Filter = {
            "base_object_classes": None,
            "exclude_base_object_classes": None,
            "leaf_object_classes": None,
            "object_ids": None,
            "is_op": None,
            "latest_only": None,
            "tags": None,
            "aliases": None,
        }
        if filter:
            query_filter.update(cast(object_query_params.Filter, as_params(filter)))
        query_filter["is_op"] = False

        response = self.server.objs_query(
            {
                "project_id": self.project_id,
                "filter": query_filter,
                "limit": None,
                "offset": None,
                "sort_by": None,
                "metadata_only": False,
                "include_storage_size": False,
                "include_tags_and_aliases": False,
            }
        )
        return response.objs

    @trace_sentry.global_trace_sentry.watch()
    def _set_call_display_name(
        self, call: Call, display_name: str | None = None
    ) -> None:
        # Removing call display name, use "" for db representation
        if display_name is None:
            display_name = ""
        req: CallUpdateParams = {
            "project_id": self.project_id,
            "call_id": cast(str, call.id),
            "display_name": elide_display_name(display_name),
            "wb_user_id": None,
        }

        def send_call_update() -> None:
            self.server.call_update(req)

        self.future_executor.defer(send_call_update)

    def _remove_call_display_name(self, call: Call) -> None:
        self._set_call_display_name(call, None)

    def _ref_output_of(self, ref: ObjectRef) -> Call | None:
        raise NotImplementedError()

    def _op_runs(self, op_def: Op) -> Sequence[Call]:
        raise NotImplementedError()

    def _ref_uri(self, name: str, version: str, path: str) -> str:
        return ObjectRef(self.entity, self.project, name, version).uri

    def _send_file_create(self, req: FileCreateParams) -> Future[FileCreateResponse]:
        cached_res = self.send_file_cache.get(req)
        if cached_res:
            return cached_res

        name, content = cast("tuple[str, bytes]", req["file"])
        # WAL path: persist to disk; return a resolved future immediately.
        if self._wal is not None:
            digest = req.get("expected_digest") or compute_file_digest(content)
            # The record keeps the name and content keys every SDK version replays.
            record = {
                "project_id": req["project_id"],
                "name": name,
                "content": content,
                "expected_digest": req.get("expected_digest"),
            }
            self._wal.write("file_create", record)
            f: Future[FileCreateResponse] = Future()
            f.set_result(FileCreateResponse(digest=digest))
            self.send_file_cache.put(req, f)
            return f

        # Standard path: send directly to the trace server.
        def file_create_with_fallback() -> FileCreateResponse:
            try:
                return self.server.file_create(req)
            except Exception as e:
                if req.get(
                    "expected_digest"
                ) is None or not ProjectIdResolver.is_digest_validation_error(e):
                    raise
                self._handle_digest_mismatch(e, f"file://{name}")
                req["expected_digest"] = None
                return self.server.file_create(req)

        if self.future_executor_fastlane:
            res = self.future_executor_fastlane.defer(file_create_with_fallback)
        else:
            res = self.future_executor.defer(file_create_with_fallback)

        self.send_file_cache.put(req, res)

        def _evict_on_failure(fut: Future[FileCreateResponse]) -> None:
            if fut.exception() is not None:
                self.send_file_cache.delete_if(req, fut)

        res.add_done_callback(_evict_on_failure)
        return res

    @cached_property
    def inference_models(self) -> InferenceModels:
        return InferenceModels(self)

    @cached_property
    def chat(self) -> Chat:
        return Chat(self)

    @property
    def num_outstanding_jobs(self) -> int:
        """Returns the total number of pending jobs across all executors and the server.

        This property can be used to check the progress of background tasks
        without blocking the main thread.

        Returns:
            int: The total number of pending jobs
        """
        total = self.future_executor.num_outstanding_futures
        if self.future_executor_fastlane:
            total += self.future_executor_fastlane.num_outstanding_futures

        # Add call batch uploads if available
        if call_processor := _get_call_processor(self.server):
            total += call_processor.num_outstanding_jobs
        # Add feedback batch uploads if available
        if self._server_feedback_processor:
            total += self._server_feedback_processor.num_outstanding_jobs
        return total

    def finish(
        self,
        use_progress_bar: bool = True,
        callback: Callable[[FlushStatus], None] | None = None,
    ) -> None:
        """Flushes all background tasks to ensure they are processed.

        This method blocks until all currently enqueued jobs are processed,
        displaying a progress bar to show the status of the pending tasks.
        It ensures parallel processing during main thread execution and can
        improve performance when user code completes before data has been
        uploaded to the server.

        Args:
            use_progress_bar: Whether to display a progress bar during flush.
                              Set to False for environments where a progress bar
                              would not render well (e.g., CI environments).
            callback: Optional callback function that receives status updates.
                      Overrides use_progress_bar.
        """
        if use_progress_bar and callback is None:
            from weave.trace.display.client_progress_bar import (
                create_progress_bar_callback,
            )

            callback = create_progress_bar_callback()

        if callback is not None:
            self._flush_with_callback(callback=callback)
        else:
            self._flush()

        # Close the WAL (stops the background sender thread) so that
        # re-calling weave.init() doesn't leak orphaned threads.
        if self._wal is not None:
            self._wal.close()
            self._wal = None

    def flush(self) -> None:
        """Flushes background asynchronous tasks, safe to call multiple times."""
        self._flush()

    def _flush_with_callback(
        self,
        callback: Callable[[FlushStatus], None],
        refresh_interval: float = 0.1,
    ) -> None:
        """Used to wait until all currently enqueued jobs are processed.

        Args:
            callback: Optional callback function that receives status updates.
            refresh_interval: Time in seconds between status updates.
        """
        # Initialize tracking variables
        prev_job_counts = self._get_pending_jobs()

        total_completed = 0
        while self._has_pending_jobs():
            current_job_counts = self._get_pending_jobs()

            # If new jobs were added, update the total
            if (
                current_job_counts["total_jobs"]
                > prev_job_counts["total_jobs"] - total_completed
            ):
                new_jobs = current_job_counts["total_jobs"] - (
                    prev_job_counts["total_jobs"] - total_completed
                )
                prev_job_counts["total_jobs"] += new_jobs

            # Calculate completed jobs since last update
            main_completed = max(
                0, prev_job_counts["main_jobs"] - current_job_counts["main_jobs"]
            )
            fastlane_completed = max(
                0,
                prev_job_counts["fastlane_jobs"] - current_job_counts["fastlane_jobs"],
            )
            call_processor_completed = max(
                0,
                prev_job_counts["call_processor_jobs"]
                - current_job_counts["call_processor_jobs"],
            )
            feedback_processor_completed = max(
                0,
                prev_job_counts["feedback_processor_jobs"]
                - current_job_counts["feedback_processor_jobs"],
            )
            completed_this_iteration = (
                main_completed
                + fastlane_completed
                + call_processor_completed
                + feedback_processor_completed
            )

            if completed_this_iteration > 0:
                total_completed += completed_this_iteration

            status = FlushStatus(
                job_counts=current_job_counts,
                completed_since_last_update=completed_this_iteration,
                total_completed=total_completed,
                max_total_jobs=prev_job_counts["total_jobs"],
                has_pending_jobs=True,
            )

            callback(status)

            # Store current counts for next iteration
            prev_job_counts = current_job_counts

            # Sleep briefly to allow background threads to make progress
            time.sleep(refresh_interval)

        # Do the actual flush
        self._flush()

        # Final callback with no pending jobs
        final_status = FlushStatus(
            job_counts=PendingJobCounts(
                main_jobs=0,
                fastlane_jobs=0,
                call_processor_jobs=0,
                feedback_processor_jobs=0,
                total_jobs=0,
            ),
            completed_since_last_update=0,
            total_completed=total_completed,
            max_total_jobs=prev_job_counts["total_jobs"],
            has_pending_jobs=False,
        )
        callback(final_status)

    def _flush(self) -> None:
        """Used to wait until all currently enqueued jobs are processed."""
        if not self.future_executor._in_thread_context.get():
            self.future_executor.flush()
        if self.future_executor_fastlane:
            self.future_executor_fastlane.flush()
        # Draining can swap the call processor once, so drain the replacement too
        # and restart only whichever one is still live.
        call_processor = _get_call_processor(self.server)
        while call_processor is not None:
            call_processor.stop_accepting_new_work_and_flush_queue()
            replacement = _get_call_processor(self.server)
            if replacement is call_processor:
                call_processor.accept_new_work()
                break
            call_processor = replacement
        if self._server_feedback_processor:
            self._server_feedback_processor.stop_accepting_new_work_and_flush_queue()
            # Restart feedback processor processing thread after flushing
            self._server_feedback_processor.accept_new_work()
        if self._wal is not None:
            self._wal.flush()

    def _get_pending_jobs(self) -> PendingJobCounts:
        """Get the current number of pending jobs for each type.

        Returns:
            PendingJobCounts:
                - main_jobs: Number of pending jobs in the main executor
                - fastlane_jobs: Number of pending jobs in the fastlane executor
                - call_processor_jobs: Number of pending jobs in the call processor
                - feedback_processor_jobs: Number of pending jobs in the feedback processor
                - total_jobs: Total number of pending jobs
        """
        main_jobs = self.future_executor.num_outstanding_futures
        fastlane_jobs = 0
        if self.future_executor_fastlane:
            fastlane_jobs = self.future_executor_fastlane.num_outstanding_futures
        call_processor_jobs = 0
        if call_processor := _get_call_processor(self.server):
            call_processor_jobs = call_processor.num_outstanding_jobs
        feedback_processor_jobs = 0
        if self._server_feedback_processor:
            feedback_processor_jobs = (
                self._server_feedback_processor.num_outstanding_jobs
            )

        return PendingJobCounts(
            main_jobs=main_jobs,
            fastlane_jobs=fastlane_jobs,
            call_processor_jobs=call_processor_jobs,
            feedback_processor_jobs=feedback_processor_jobs,
            total_jobs=main_jobs
            + fastlane_jobs
            + call_processor_jobs
            + feedback_processor_jobs,
        )

    def _has_pending_jobs(self) -> bool:
        """Check if there are any pending jobs.

        Returns:
            True if there are pending jobs, False otherwise.
        """
        return self._get_pending_jobs()["total_jobs"] > 0


class PendingJobCounts(TypedDict):
    """Counts of pending jobs for each type."""

    main_jobs: int
    fastlane_jobs: int
    call_processor_jobs: int
    feedback_processor_jobs: int
    total_jobs: int


class FlushStatus(TypedDict):
    """Status information about the current flush operation."""

    # Current job counts
    job_counts: PendingJobCounts

    # Tracking of completed jobs
    completed_since_last_update: int
    total_completed: int

    # Maximum number of jobs seen during this flush operation
    max_total_jobs: int

    # Whether there are any pending jobs
    has_pending_jobs: bool


def get_parallelism_settings() -> tuple[int | None, int | None]:
    total_parallelism = client_parallelism()

    # if user has explicitly set 0 or 1 for total parallelism,
    # don't use fastlane executor
    if total_parallelism is not None and total_parallelism <= 1:
        return total_parallelism, 0

    # if total_parallelism is None, calculate it
    if total_parallelism is None:
        total_parallelism = min(
            MAX_AUTO_PARALLELISM, (os.cpu_count() or 1) + PARALLELISM_CPU_PADDING
        )

    # use 50/50 split between main and fastlane
    parallelism_main = int(total_parallelism * (1 - BACKGROUND_PARALLELISM_MIX))
    parallelism_fastlane = total_parallelism - parallelism_main

    return parallelism_main, parallelism_fastlane


def _build_anonymous_op(name: str, config: dict[str, Any] | None = None) -> Op:
    if config is None:

        def op_fn(*args, **kwargs):  # type: ignore
            # Code-capture unavailable for this op
            pass

    else:

        def op_fn(*args, **kwargs):  # type: ignore
            # Code-capture unavailable for this op
            op_config = config

    op_fn.__name__ = name
    op = op_deco(op_fn)
    op = as_op(op)
    op.name = name
    return op


def redact_sensitive_keys(obj: Any) -> Any:
    # We should NEVER mutate reffed objects.
    #
    # 1. This code builds new objects that no longer have refs
    # 2. Even if we did an in-place edit, that would invalidate the ref (since
    # the ref is to the object's digest)
    if get_ref(obj):
        return obj

    if isinstance(obj, dict):
        dict_res = {}
        for k, v in obj.items():
            if isinstance(k, str) and should_redact(k):
                dict_res[k] = REDACTED_VALUE
            else:
                dict_res[k] = redact_sensitive_keys(v)
        return dict_res

    elif isinstance(obj, list):
        list_res = []
        for v in obj:
            list_res.append(redact_sensitive_keys(v))
        return list_res

    elif isinstance(obj, tuple):
        tuple_res = []
        for v in obj:
            tuple_res.append(redact_sensitive_keys(v))
        return tuple(tuple_res)

    elif dataclasses.is_dataclass(obj):
        return redact_dataclass_fields(obj, redact_sensitive_keys)

    return obj


def sanitize_object_name(name: str) -> str:
    # Replaces any non-alphanumeric characters with a single dash and removes
    # any leading or trailing dashes. This is more restrictive than the DB
    # constraints and can be relaxed if needed.
    res = re.sub(r"([._-]{2,})+", "-", re.sub(r"[^\w._]+", "-", name)).strip("-_")
    if not res:
        raise ValueError(f"Invalid object name: {name}")
    if len(res) > MAX_OBJECT_NAME_LENGTH:
        res = res[:MAX_OBJECT_NAME_LENGTH]
    return res


def _warn_if_object_name_truncated(name: str, object_id: str) -> None:
    """Report a name that did not fit the id it is published under."""
    if len(name) <= MAX_OBJECT_NAME_LENGTH or len(object_id) < MAX_OBJECT_NAME_LENGTH:
        return

    # Do not remember what the level suppressed; raising it later must still report.
    if not logger.isEnabledFor(logging.WARNING):
        return

    log_once(
        logger.warning,
        f"Object name {name!r} is longer than {MAX_OBJECT_NAME_LENGTH} characters and is "
        f"published as {object_id!r}. Names whose sanitized forms only differ past that "
        f"limit become one object.",
    )


def _get_call_processor(server: Any) -> Any:
    """Get the call processor from a server, traversing through middleware wrappers.

    The production client (RemoteHTTPTraceServer) uses batching and
    has a call_processor. This traverses through middleware like
    CachingMiddlewareTraceServer to find it.

    Returns None for direct backend servers (used in tests).
    """
    if hasattr(server, "call_processor"):
        return server.call_processor
    if hasattr(server, "_next_trace_server"):
        return _get_call_processor(server._next_trace_server)
    return None

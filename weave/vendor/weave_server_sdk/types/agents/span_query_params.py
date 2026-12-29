# File generated from our OpenAPI spec by Stainless. See CONTRIBUTING.md for details.

from __future__ import annotations

from typing import Union, Iterable, Optional
from datetime import datetime
from typing_extensions import Literal, Required, Annotated, TypeAlias, TypedDict

from ..._types import SequenceNotStr
from ..._utils import PropertyInfo
from ..shared_params.eq_operation import EqOperation
from ..shared_params.gt_operation import GtOperation
from ..shared_params.in_operation import InOperation
from ..shared_params.gte_operation import GteOperation
from ..shared_params.not_operation import NotOperation

__all__ = [
    "SpanQueryParams",
    "CustomAttrColumn",
    "GroupBy",
    "GroupDistribution",
    "GroupDistributionValue",
    "GroupFilter",
    "GroupFilterMeasure",
    "GroupFilterMeasureFilter",
    "GroupFilterMeasureFilterExpr",
    "GroupFilterMeasureFilterExprLtOperation",
    "GroupFilterMeasureFilterExprLteOperation",
    "GroupFilterMeasureValue",
    "GroupFilterGroupBy",
    "InsightFilter",
    "Measure",
    "MeasureFilter",
    "MeasureFilterExpr",
    "MeasureFilterExprLtOperation",
    "MeasureFilterExprLteOperation",
    "MeasureValue",
    "Query",
    "QueryExpr",
    "QueryExprLtOperation",
    "QueryExprLteOperation",
    "SignalFilters",
    "SignalFiltersRating",
    "SortBy",
    "TagFilter",
]


class SpanQueryParams(TypedDict, total=False):
    project_id: Required[str]

    custom_attr_columns: Iterable[CustomAttrColumn]

    group_by: Optional[Iterable[GroupBy]]

    group_distributions: Iterable[GroupDistribution]

    group_filters: Iterable[GroupFilter]

    include_costs: bool

    include_details: bool

    include_message_previews: bool

    insight_filter_scope: Literal["any_trace_in_conversation", "trace"]
    """
    Match each Insights filter on any trace in the conversation or all filters on
    the queried trace. At trace scope, failures match the turns they are attributed
    to.
    """

    insight_filters: Iterable[InsightFilter]

    limit: int

    measures: Iterable[Measure]

    offset: int

    query: Optional[Query]

    signal_filters: Optional[SignalFilters]

    sort_by: Optional[Iterable[SortBy]]
    """
    Without `group_by`, sorts span rows by a span column such as `started_at`,
    `ended_at` or `input_tokens`; the default is `started_at` descending. With
    `group_by`, sorts groups by a group key alias, a measure alias, or an aggregate:
    `last_seen`, `first_seen`, `span_count`, `invocation_count`,
    `conversation_count`, `error_count`, `total_duration_ms` or a `total_*_tokens`
    sum; the default is the first measure, else `last_seen` descending. Span columns
    such as `started_at` are rejected for grouped queries.
    """

    started_after: Annotated[Union[str, datetime, None], PropertyInfo(format="iso8601")]

    started_before: Annotated[Union[str, datetime, None], PropertyInfo(format="iso8601")]

    tag_filter: Optional[TagFilter]
    """Filter by live tag assignments on a conversation or trace."""


class CustomAttrColumn(TypedDict, total=False):
    """Reference to a span field or typed custom attribute map value."""

    key: Required[str]

    source: Literal[
        "field", "derived", "custom_attrs_string", "custom_attrs_int", "custom_attrs_float", "custom_attrs_bool"
    ]


class GroupBy(TypedDict, total=False):
    """Reference to a field or map-key that spans should be grouped by.

    `source="field"` targets a semantic span field (`agent.name`) or direct
    span column (`agent_name`), allowlisted server-side. `source="column"` is
    accepted for existing callers.
    The other sources target keys inside the typed custom attribute Map columns,
    which accept arbitrary user-defined keys.
    """

    key: Required[str]
    """Field or map key to group by.

    For `source="field"` (or `"column"`), allowed span columns: agent*id,
    agent_name, agent_version, conversation_id, error_type, eval_evaluation_name,
    eval_example_id, eval_kind, eval_predict_and_score_call_id, eval_row_digest,
    eval_run_id, eval_trial_index, main_agent_id, main_agent_name, operation_name,
    parent_call_id, parent_call_trace_id, provider_name, request_model,
    response_model, span_id, span_kind, span_name, status_code, tool_call_id,
    tool_name, tool_type, trace_id, user_email, user_id, wb_run_id, wb_user_id,
    workflow_name. Dotted semantic-convention aliases that resolve to one of those
    columns (e.g. `agent.name`, `operation.name`) are also accepted. For
    `custom_attrs*\\**` sources, any user-defined custom attribute key.
    """

    alias: Optional[str]

    source: Literal[
        "field", "column", "custom_attrs_string", "custom_attrs_int", "custom_attrs_float", "custom_attrs_bool"
    ]


class GroupDistributionValue(TypedDict, total=False):
    """Reference to a span field or typed custom attribute map value."""

    key: Required[str]

    source: Literal[
        "field", "derived", "custom_attrs_string", "custom_attrs_int", "custom_attrs_float", "custom_attrs_bool"
    ]


class GroupDistribution(TypedDict, total=False):
    """One custom attribute distribution to compute per returned span group."""

    alias: Required[str]

    value: Required[GroupDistributionValue]
    """Reference to a span field or typed custom attribute map value."""

    bins: int

    top_n: int


class GroupFilterMeasureFilterExprLtOperation(TypedDict, total=False):
    """Less than comparison.

    Example:
        ```
        {"$lt": [{"$getField": "summary.usage.tokens"}, {"$literal": 100}]}
        ```
    """

    lt: Required[Annotated[Iterable[object], PropertyInfo(alias="$lt")]]


class GroupFilterMeasureFilterExprLteOperation(TypedDict, total=False):
    """Less than or equal comparison.

    Example:
        ```
        {"$lte": [{"$getField": "summary.usage.tokens"}, {"$literal": 100}]}
        ```
    """

    lte: Required[Annotated[Iterable[object], PropertyInfo(alias="$lte")]]


GroupFilterMeasureFilterExpr: TypeAlias = Union[
    "AndOperation",
    "OrOperation",
    NotOperation,
    EqOperation,
    GtOperation,
    GroupFilterMeasureFilterExprLtOperation,
    GteOperation,
    GroupFilterMeasureFilterExprLteOperation,
    InOperation,
    "ContainsOperation",
]


class GroupFilterMeasureFilter(TypedDict, total=False):
    expr: Required[Annotated[GroupFilterMeasureFilterExpr, PropertyInfo(alias="$expr")]]
    """Logical AND. All conditions must evaluate to true.

    Example:
    ` { "$and": [ {"$eq": [{"$getField": "op_name"}, {"$literal": "predict"}]}, {"$gt": [{"$getField": "summary.usage.tokens"}, {"$literal": 1000}]} ] } `
    """


class GroupFilterMeasureValue(TypedDict, total=False):
    """Reference to a span field or typed custom attribute map value."""

    key: Required[str]

    source: Literal[
        "field", "derived", "custom_attrs_string", "custom_attrs_int", "custom_attrs_float", "custom_attrs_bool"
    ]


class GroupFilterMeasure(TypedDict, total=False):
    """One aggregate measure computed over spans in a group or bucket."""

    aggregation: Required[Literal["sum", "avg", "min", "max", "count", "count_distinct", "count_true", "count_false"]]

    alias: Required[str]

    filter: Optional[GroupFilterMeasureFilter]

    value: Optional[GroupFilterMeasureValue]
    """Reference to a span field or typed custom attribute map value."""

    value_type: Optional[Literal["datetime", "number", "boolean", "string"]]


class GroupFilterGroupBy(TypedDict, total=False):
    """Reference to a field or map-key that spans should be grouped by.

    `source="field"` targets a semantic span field (`agent.name`) or direct
    span column (`agent_name`), allowlisted server-side. `source="column"` is
    accepted for existing callers.
    The other sources target keys inside the typed custom attribute Map columns,
    which accept arbitrary user-defined keys.
    """

    key: Required[str]
    """Field or map key to group by.

    For `source="field"` (or `"column"`), allowed span columns: agent*id,
    agent_name, agent_version, conversation_id, error_type, eval_evaluation_name,
    eval_example_id, eval_kind, eval_predict_and_score_call_id, eval_row_digest,
    eval_run_id, eval_trial_index, main_agent_id, main_agent_name, operation_name,
    parent_call_id, parent_call_trace_id, provider_name, request_model,
    response_model, span_id, span_kind, span_name, status_code, tool_call_id,
    tool_name, tool_type, trace_id, user_email, user_id, wb_run_id, wb_user_id,
    workflow_name. Dotted semantic-convention aliases that resolve to one of those
    columns (e.g. `agent.name`, `operation.name`) are also accepted. For
    `custom_attrs*\\**` sources, any user-defined custom attribute key.
    """

    alias: Optional[str]

    source: Literal[
        "field", "column", "custom_attrs_string", "custom_attrs_int", "custom_attrs_float", "custom_attrs_bool"
    ]


class GroupFilter(TypedDict, total=False):
    """Range filter over one grouped span measure."""

    measure: Required[GroupFilterMeasure]
    """One aggregate measure computed over spans in a group or bucket."""

    group_by: Iterable[GroupFilterGroupBy]

    max: Annotated[Union[float, Union[str, datetime], None], PropertyInfo(format="iso8601")]

    min: Annotated[Union[float, Union[str, datetime], None], PropertyInfo(format="iso8601")]


class InsightFilter(TypedDict, total=False):
    """Conversation filter backed by extracted Insights data in ClickHouse.

    Values within one filter are ORed, while multiple filters are ANDed. Topic
    filters use stable topic IDs that span successful clustering runs.
    """

    field: Required[
        Literal[
            "intent_category",
            "intent_sentiment",
            "failure_category",
            "failure_severity",
            "intent_topic_id",
            "failure_topic_id",
        ]
    ]

    values: Required[SequenceNotStr[str]]
    """Values to match.

    intent_sentiment accepts only frustrated, dissatisfied, neutral, satisfied,
    delighted; failure_severity accepts only info, major, or minor.
    """

    exclude: bool
    """Exclude conversations matching any value in this filter."""


class MeasureFilterExprLtOperation(TypedDict, total=False):
    """Less than comparison.

    Example:
        ```
        {"$lt": [{"$getField": "summary.usage.tokens"}, {"$literal": 100}]}
        ```
    """

    lt: Required[Annotated[Iterable[object], PropertyInfo(alias="$lt")]]


class MeasureFilterExprLteOperation(TypedDict, total=False):
    """Less than or equal comparison.

    Example:
        ```
        {"$lte": [{"$getField": "summary.usage.tokens"}, {"$literal": 100}]}
        ```
    """

    lte: Required[Annotated[Iterable[object], PropertyInfo(alias="$lte")]]


MeasureFilterExpr: TypeAlias = Union[
    "AndOperation",
    "OrOperation",
    NotOperation,
    EqOperation,
    GtOperation,
    MeasureFilterExprLtOperation,
    GteOperation,
    MeasureFilterExprLteOperation,
    InOperation,
    "ContainsOperation",
]


class MeasureFilter(TypedDict, total=False):
    expr: Required[Annotated[MeasureFilterExpr, PropertyInfo(alias="$expr")]]
    """Logical AND. All conditions must evaluate to true.

    Example:
    ` { "$and": [ {"$eq": [{"$getField": "op_name"}, {"$literal": "predict"}]}, {"$gt": [{"$getField": "summary.usage.tokens"}, {"$literal": 1000}]} ] } `
    """


class MeasureValue(TypedDict, total=False):
    """Reference to a span field or typed custom attribute map value."""

    key: Required[str]

    source: Literal[
        "field", "derived", "custom_attrs_string", "custom_attrs_int", "custom_attrs_float", "custom_attrs_bool"
    ]


class Measure(TypedDict, total=False):
    """One aggregate measure computed over spans in a group or bucket."""

    aggregation: Required[Literal["sum", "avg", "min", "max", "count", "count_distinct", "count_true", "count_false"]]

    alias: Required[str]

    filter: Optional[MeasureFilter]

    value: Optional[MeasureValue]
    """Reference to a span field or typed custom attribute map value."""

    value_type: Optional[Literal["datetime", "number", "boolean", "string"]]


class QueryExprLtOperation(TypedDict, total=False):
    """Less than comparison.

    Example:
        ```
        {"$lt": [{"$getField": "summary.usage.tokens"}, {"$literal": 100}]}
        ```
    """

    lt: Required[Annotated[Iterable[object], PropertyInfo(alias="$lt")]]


class QueryExprLteOperation(TypedDict, total=False):
    """Less than or equal comparison.

    Example:
        ```
        {"$lte": [{"$getField": "summary.usage.tokens"}, {"$literal": 100}]}
        ```
    """

    lte: Required[Annotated[Iterable[object], PropertyInfo(alias="$lte")]]


QueryExpr: TypeAlias = Union[
    "AndOperation",
    "OrOperation",
    NotOperation,
    EqOperation,
    GtOperation,
    QueryExprLtOperation,
    GteOperation,
    QueryExprLteOperation,
    InOperation,
    "ContainsOperation",
]


class Query(TypedDict, total=False):
    expr: Required[Annotated[QueryExpr, PropertyInfo(alias="$expr")]]
    """Logical AND. All conditions must evaluate to true.

    Example:
    ` { "$and": [ {"$eq": [{"$getField": "op_name"}, {"$literal": "predict"}]}, {"$gt": [{"$getField": "summary.usage.tokens"}, {"$literal": 1000}]} ] } `
    """


class SignalFiltersRating(TypedDict, total=False):
    op: Required[Literal["gte", "gt", "lte", "lt", "eq"]]

    scorer_key: Required[str]

    value: Required[float]


class SignalFilters(TypedDict, total=False):
    ratings: Iterable[SignalFiltersRating]

    tags: SequenceNotStr[str]


class SortBy(TypedDict, total=False):
    """Sort specification for agent query endpoints."""

    field: Required[str]

    direction: Literal["asc", "desc"]


class TagFilter(TypedDict, total=False):
    """Filter by live tag assignments on a conversation or trace."""

    tag_ids: Required[SequenceNotStr[str]]
    """Match live assignments of any listed tag."""

    exclude: bool
    """Exclude matches instead of including them."""

    scope: Literal["any_trace_in_conversation", "trace"]
    """Match tags on any trace in the conversation or on the queried trace."""


from ..shared_params.or_operation import OrOperation
from ..shared_params.and_operation import AndOperation
from ..shared_params.contains_operation import ContainsOperation

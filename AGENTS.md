# Agent instructions for `weave` repository

## Core Rules

- When you learn something new about the codebase or introduce a new concept, update this file (`AGENTS.md`) to reflect the new knowledge. This is YOUR FILE! It should grow and evolve with you.
- If there is something that doesn't make sense architecturally, devex-wise, or product-wise, please update the `Requests to Humans` section below.
- Always follow the established coding patterns and conventions in the codebase.
- Document any significant architectural decisions or changes.
- Prefer no code comments; when needed, use one line for a non-obvious invariant.

## The trace server moved to wandb/core (2026-10-13)

Since 2026-10-13 the trace server runs from wandb/core, in `services/weave-trace/src/trace_server_backend/` (wandb/core#58291). Send changes to the server, its migrations and its tests there, not to `weave/trace_server/`, `tests/trace_server/` or `tests/trace_server_migrator/` in this repo: wandb/weave#8018 deleted that copy. The server's API types live in core too, in `services/weave-trace/src/trace_server_backend/contract/` (wandb/core#58624), and the UI's builtin object schema is generated from that copy (wandb/core#58719). This repo has no `weave/shared/` any more: the client sends plain dicts in the generated client's params shape and reads the generated client's types. A request or response field is therefore added in core only and reaches the client with the regenerated client (see *Generated Files* below); a weave PR is needed only for client code that sets or reads it. The exception is the client's own copies of server models, which ignore or reject fields they do not know: the query, filter and sort models that a `SavedView` or `Monitor` stores, in `weave/trace/builtin_object_classes/query.py`, and the `Feedback` rows `get_feedback` returns, in `weave/trace/feedback.py`. A field the server adds to those needs a PR here too. PRs that add files under the old server paths or `weave/shared/` need a review from their code owners. The generated model provider and cost files are regenerated in core too, with `make update_model_providers` and `make update_costs` in `services/weave-trace`.

## Recording authenticated HTTP requests

Test fixtures that record generated-client requests attach event hooks to the
existing HTTP client. Replacing that client drops its credential-backed HTTPX
authentication.

## Python Import Rules

**IMPORTANT: Always place imports at the top of Python files.**

- All imports must be at the module level (top of the file), not inside functions or methods.
- The only exceptions are:
  - Circular import avoidance (must be documented with a comment explaining why)
  - Optional dependencies that may not be installed (must be wrapped in try/except)
  - TYPE_CHECKING imports for type hints only
- Note: Imports inside functions are not caught by linting. **Agents must self-enforce this rule.**

❌ **Never do this:**

```python
def my_function():
    import re  # BAD: import inside function
    return re.match(...)
```

✅ **Always do this:**

```python
import re  # GOOD: import at top of file

def my_function():
    return re.match(...)
```

## Development Setup

### Local Development (uv)

This project uses `uv` for dependency management. Dependencies are organized into **dependency-groups** (not extras) in `pyproject.toml`.

**Quick reference:**

- **Run tests**: `uv run --group test python -m pytest <path> -v`
- **Run linting**: `uvx ruff check <path>`
- **Run lint with auto-fix**: `uvx ruff check --fix <path>`

**Common pitfalls:**

- Do NOT use bare `python -m pytest` — the `python` on PATH may be from a uv cache, not the project `.venv`. Always use `uv run`.
- Do NOT use `--extra test` — `test` is a dependency-group, not an optional-dependency. Use `--group test`.
- `ruff` is not installed in any project dependency group. Use `uvx ruff` to run it.
- Ruff now enforces `PLW` rules. `PLW0602`, `PLW0603`, `PLW1641`, and `PLW3201` are handled with spot-level inline `# noqa` on specific lines (not global/per-file ignore). Prefer fixing code first; if intentional, suppress only the exact line.
- Be careful with `PLW1514` autofixes on serialization-sensitive code (`weave/type_handlers/Content/content.py`, `weave/type_handlers/Audio/audio.py`): adding `encoding=` changed behavior/tests, so these files are explicitly ignored for that rule.

### PyPI release publishing

`uv build` resolves the unconstrained `hatchling` build requirement in an
isolated environment. Keep the pinned `pypa/gh-action-pypi-publish` action new
enough to validate the Core Metadata version emitted by current Hatchling; for
example, Hatchling 1.32 emits Metadata 2.5, which requires the action's Twine 7
and Packaging 26 stack rather than Twine 6.1 and Packaging 25.

### Codex Development (nox)

- Your machine should be setup for you automatically via `bin/codex_setup.sh`
- If you encounter any setup issues:
  1. Check the setup script for potential problems
  2. Update `bin/codex_setup.sh` with necessary fixes
  3. Document any manual steps required in this section

_Important:_ For OpenAI Codex agents (most likely you!), your environment does not have internet access. If you need something setup beforehand, this is where you need to do it.

## Codebase Structure

### Main Components

- `weave/` - Core implementation
  - `weave/` - Python package implementation

### W&B authentication

The Python SDK resolves either an API key or a federated identity token through
`weave/wandb_interface/auth.py`. Federated identity uses
`WANDB_IDENTITY_TOKEN_FILE`, exchanges the assertion at the W&B
`/oidc/token` endpoint, caches access tokens under
`WANDB_CREDENTIALS_FILE`, and applies Bearer auth to every W&B and Weave
transport. Failed token exchanges are cached in-process for 30 seconds to
prevent request traffic from repeatedly calling an unavailable token endpoint.
If the credentials file is not writable, the exchanged token remains cached
in-process and credential persistence emits one warning per credentials object.
Weave credential-cache writes and invalidation share a sidecar file lock across
processes. Keep the lock around the complete read/compare/update operation and
leave network token exchange outside it. Lock timeouts use in-process caching.

## Generated Files — Do Not Hand-Edit

`weave/vendor/weave_server_sdk/` is the generated Weave Trace API client, copied
in from wandb/core rather than depended on because it is not published to PyPI.
Never edit it by hand — regenerate it in core, then re-run
`scripts/vendor_weave_server_sdk.py` with `--sdk-output` and `--core`. See
`weave/vendor/README.md`. The Node SDK copy lives at
`sdks/node/src/vendor/weave-server-sdk/` and is refreshed the same way with
`scripts/vendor_node_weave_server_sdk.py`. See `sdks/node/src/vendor/README.md`.

A new field on a trace-server request is not a reason to regenerate or edit
either vendored client, or its `origin.json`, in that same PR. Core's OpenAPI
spec does not contain the field until the server's copy in core has it and core
exports the spec. The Stainless bot opens the PR that updates these copies. Until that
PR lands, a Python binding that passes every request key into the generated
method raises `TypeError` on the new name. The binding method pops the field
from the request into `extra_body`, under the comment
`# The vendored SDK is generated from core and may lag this server's API.`, so
grepping that line finds every live bridge, and client code that sends the
field casts its dict to the params TypedDict, under the same comment. Dump a
nested model yourself: the client's encoder serializes a bare `BaseModel` with
`exclude_unset=True` and drops every default the caller did not set. Delete
those lines once the bot PR has merged. The Node client takes one body object,
so it does not need that bridge.

Persisted `AgentDashboard` objects intentionally use a closed, discriminated
schema. Supported panel variants and their configuration fields must be added
to `builtin_object_classes/agent_dashboard.py`; do not replace panel settings
with an untyped dictionary. The trace server and the Core frontend types use
the copy in wandb/core,
`services/weave-trace/src/trace_server_backend/contract/interface/builtin_object_classes/agent_dashboard.py`:
change it too, then run `make export-builtin-object-schemas` in
`services/weave-trace` and `bun run generate:weave-schemas` in `frontends/app`.

### Trace Server API / Node SDK Schema

When trace-server request or response models, or route schemas, change, leave
both vendored clients alone in that PR. The rule is in the vendor paragraph
above: core has to export the spec before either client can learn the change,
and the bot does the refresh.

`weave.invoking_span` (`{trace_id, span_id}`, hex) points from a call to the
OTel span that was current when it started — an agent's
`execute_tool` span in the case it is built for, but any ambient instrumentation
qualifies. `create_call` writes it on _every_ call started inside that span, not
just the outermost one: skipping when the parent call already carries it marks
every other level, because the check reads the parent's recorded state and the
parent may itself have skipped. A reader must treat a missing key and a pair
that matches no span as normal — the write does not check that the span reaches
our backend. Spans opened by `weave.trace.server_tracing` (and by its copy in
the trace server in wandb/core) are the one exclusion, and
they are recognised through `WEAVE_SERVER_SPAN_KEY` on the context rather than
off the span object, which under the OTel→DD bridge is not an SDK span.

`WeaveClient.createCall` in the Node SDK writes the same key with the same
meaning, but sees fewer spans. That SDK registers no OTel context manager and
never calls `startActiveSpan`, so its own spans never become current and
`getActiveSpan` returns only instrumentation the user installed themselves.
Linking the `execute_tool` spans the `openai-agents` and `google_adk`
integrations emit has to read those integrations' own state instead — the
agents SDK keeps its current span in its own AsyncLocalStorage, and the ADK
plugin keeps a map of open tool spans.

If `sdks/node/node_modules` is missing, run `pnpm install --frozen-lockfile` in `sdks/node` first. Do not use `npm install`; this SDK is pinned to pnpm.

## Python Testing Guidelines

### Test Framework

- Testing is managed by `nox` with multiple shards for different Python versions
- Each shard represents specific package configurations

### Server fixtures (do NOT hand-roll fake servers)

- **Never create a `_FakeServer`, stub, or mock `TraceServerInterface`** to test
  server-side logic. Use the existing `client` fixture (gives `client.server` +
  `client.project_id`) or the `trace_server` fixture, which run against core's
  trace server over HTTP. Build inputs with the real APIs
  (`obj_create`, `table_create`, etc.). Mock only external services we don't own.

### Current logical calls

- `calls_complete` uses `ReplacingMergeTree(created_at)`, so more than one
  physical version of a call can remain visible until background merges run.
- Set `CallsQueryReq.latest_only=True` when correctness requires filtering the
  current logical version. It enables ClickHouse `FINAL` for that request, so
  use it for bounded correctness-sensitive reads rather than broad list scans.

### Assert on the complete payload (no substring / membership checks)

Assert on the **full value**, not that a fragment appears somewhere inside a
stringified payload. Substring (`in`) and membership checks pass on accidental
matches and let the rest of the payload drift undetected, so prefer them only
when membership in a collection is genuinely the contract under test.

❌ **Never do this:**

```python
assert "short memo" in msg                 # substring of a serialized blob
assert "error" in str(response)
assert "note" in feedback.payload          # key-presence instead of value
```

✅ **Always do this:**

```python
assert feedback.payload == {"note": "short memo", "emoji": "👍"}  # whole object
assert feedback.payload["note"] == "short memo"                   # exact field
```

If you only care about one field, pin that field with `==`; if you care about
the shape, compare the whole dict/object. The same rule applies to SQL: assert
the complete query string, never `assert "WHERE x" in sql`.

### VCR isolation (integration tests)

- Integration tests replay provider traffic from VCR cassettes while other
  requests pass through to real servers. vcrpy's urllib3 passthrough (for
  example `ignore_hosts` traffic) wraps real sends in `force_reset()`, which
  briefly unpatches httpx/httpcore globally and lets provider calls escape an
  active cassette to the live API (seen as real OpenAI 429s in CI).
  `tests/integrations/conftest.py` carries an autouse fixture that prevents
  this — read its docstring before touching VCR config, and keep
  `tests/integrations/langchain/test_vcr_isolation.py` green.
- Corollary: a real provider 4xx during a `record_mode="none"` cassette means
  VCR's patches were absent at request time (an isolation bug), not that the
  cassette failed to match — matching failures raise
  `CannotOverwriteExistingCassetteException` instead.

### Key Test Shards

Focus on these primary test shards:

- `tests-3.12(shard='trace')` - Core tracing functionality
- `tests-3.12(shard='flow')` - Higher level work"flow" objects
- `tests-3.12(shard='trace_server_bindings')` - Server bindings

The Claude Agent SDK shard combines server-backed calls tests with
no-server OTel tests. PR CI runs `tests-3.10(shard='claude_agent_sdk')` once
without a marker filter, so both kinds of test run.
Calls-based tests must include the integration's intentional text and thinking
child calls in exact operation-set assertions.

TypeSafe `system_one` tests live in `tests/integrations/typesafe/` and mock
the SDK's HTTP transport. They do not use the trace server. PR CI runs
`tests-3.13(shard='typesafe')` once, without `-m trace_server`. Node tests are
`sdks/node/src/__tests__/integrations/typesafe.test.ts`.

Every other shard, `flow` included, is run by CI with `-m "trace_server"`, and
that filter comes from the workflow and `.github/scripts/run_nox_shards.py`
rather than from `noxfile.py`. A test that uses no server fixture therefore
never runs in CI unless it carries `@pytest.mark.trace_server` itself.

### Running Tests

**IMPORTANT**: Any test depending on the `client` or `trace_server` fixture runs against core's trace server over HTTP, so that server must be running (see *Trace server* below). Tests without a server fixture need nothing.

#### Basic Test Commands

1. Run all tests in a specific shard: `nox --no-install -e "tests-3.12(shard='trace')"`
2. Run a specific test by appending `-- [test]` like so: `nox --no-install -e "tests-3.12(shard='trace')" -- tests/trace/test_client_trace.py::test_simple_op`
3. Run linting: `nox --no-install -e lint` (Note: This will modify files)

_Important:_ Since you don't have internet access, you must run `nox` with `--no-install`. We have pre-installed the requirements on the above shards.

#### Critical Path Information

**Test paths must be relative to the repository root**, not the `tests/` directory.

Examples:

- ✅ CORRECT: `-- tests/trace/test_dataset.py::test_basic_dataset_lifecycle`
- ❌ WRONG: `-- trace/test_dataset.py::test_basic_dataset_lifecycle`

#### Trace server

Every request goes to the server at `WF_TRACE_SERVER_URL` with
`WANDB_API_KEY`, and the `trace_server` fixture calls its
`POST /testonly/reset` before each test. Only the app in wandb/core's
`services/weave-trace/src/tests/support/resettable_trace_server.py` has that
route; `.github/scripts/start-trace-server.sh` shows how CI runs it. The key
must belong to a user named `shawn` (`TEST_ENTITY`). The reset is
database-wide, so each test process needs its own server. To run xdist
workers, list one server per worker, comma-separated, in
`WEAVE_TEST_TRACE_SERVER_URLS`: worker `gwN` takes entry N, counting from 0.

```bash
WF_TRACE_SERVER_URL=http://127.0.0.1:6345 WANDB_API_KEY=<shawn-api-key> WANDB_BASE_URL=http://localhost:8080 nox --no-install -e "tests-3.12(shard='trace')" -- tests/trace/test_dataset.py::test_basic_dataset_lifecycle
```

`WANDB_BASE_URL` points at the W&B server the trace server uses; the
`ensure_project` fixture creates extra projects there.

CI runs every server-backed shard this way (`trace-tests` in
`.github/workflows/test.yaml`), on several servers per job; shards that share a
job run side by side with `.github/scripts/run_nox_shards.py`. A test that
needs the server's internals (its SQL, storage, middleware layers) belongs in
wandb/core next to the server.

Writing a test against the server:

- The server stamps the user on every write and rejects a `wb_user_id` in the
  request. Do not send one; compare against the `wb_user_id` fixture, which is
  the W&B user id the server stamps.
- Refs and project ids must name a project that exists. Use
  `client.project_id`, or `ensure_project("name")` for a second project.
- Server errors arrive as the server's exception class (`NotFoundError`,
  `InvalidRequest`, `ValueError`, ...). The tests-only
  `HTTPErrorDecodingTraceServer` rebuilds them from the response body.
  Production bodies do not name the exception class, on purpose; core's
  resettable test server adds `error_type` and the exception's fields.
- The HTTP route returns only the columns a `CallsQueryReq.columns` asks for
  (plus ids, names and timestamps), so request every column the test reads.
- An object digest covers the refs inside it in their internal form, so it
  depends on the server's project id. Compare with the ref `weave.publish`
  returned, not with a pinned digest.

#### Environment Issues

**Color Flag Conflicts:**
If you encounter an error like `Can not specify both --no-color and --force-color`, this is due to conflicting environment variables. Unset them before running nox:

```bash
unset NO_COLOR FORCE_COLOR && nox --no-install -e "tests-3.12(shard='trace')" -- tests/trace/test_dataset.py::test_basic_dataset_lifecycle
```

**Prek stashing behavior:**
`nox --no-install -e lint` runs `prek`, and prek stashes unstaged changes before running hooks. If you need to validate a fix to one file (for example with `--mypy-only`), stage that file first or run the checker directly, otherwise hooks may run against older content.

#### Reinstalling Dependencies

If you encounter import errors or missing modules, reinstall the test shard environment:

```bash
nox --install-only -e "tests-3.12(shard='trace')"
```

Then run your tests with `--no-install` as usual.

### LangChain Integration Tests

The langchain integration tests work fully on macOS including chromadb/vector store tests.

**Running LangChain Tests:**

```bash
nox --no-install -e "tests-3.12(shard='langchain')" -- tests/integrations/langchain/
```

## Typescript Testing Guidelines

The Node SDK (`sdks/node`) is a **pnpm** project — it ships a `pnpm-lock.yaml`
and pins `"packageManager": "pnpm@10.8.1"` in `package.json`. Do **not** run
`npm i`: npm's resolver crashes trying to dedupe pnpm's symlink `node_modules`
(`TypeError: Cannot read properties of null (reading 'matches')`).

```
cd sdks/node
pnpm install
pnpm test
```

To run an example (e.g. the Claude Agent SDK demo), `dist/` must be built first
(`import 'weave'` self-resolves via the package `exports` to `dist/index.mjs`);
`pnpm install` builds it via the `prepare` script. Then:

```
pnpm exec tsx examples/claudeAgents.ts
```

Pure ESM auto-instrumentation requires the `weave/instrument` loader. For
one-off `tsx` live validation scripts where that loader is not installed, call
`wrapClaudeAgentSdk()` and consume the returned module view so tracing is
deterministic.

### TypeScript public type exports

- The published TypeScript reference is generated by TypeDoc from
  `sdks/node/src/index.ts`, and TypeDoc documents only what that entry point
  exports. A public alias such as `export type AgentSpan = AgentSpanSchema`
  renders as an unlinked name with no fields unless `AgentSpanSchema` is
  exported too.
- When a public signature names a type from `traceServerTypes.ts`, export that
  type and every type its fields reference from `index.ts`, as `CallSchema` and
  the agent schemas are. Import it under its own name; a local `as` rename
  shows up on the reference page as a name the source never declares.

### TypeScript integration metadata

- `sdks/node/src/integrations/integrationMetadata.ts` remains shared:
  `asAttributes()` supplies nested provenance to Weave-call integrations, while
  `asOtelAttributes()` supplies canonical `weave.integration.name` and
  `weave.integration.version` identity to OTel integrations and preserves
  flattened `weave.integration.meta.*` provenance. OTel scalar metadata stays
  typed; non-scalar values are stringified.

### TypeScript Anthropic message batches

- A batch result is a discriminated union and only its `succeeded` variant
  carries a `message`; a batch ends when every request has succeeded, errored,
  been canceled or expired. Read `message` without checking the discriminator
  and the reducer stores `undefined`, which the usage summarizer then throws on,
  out of the stream iterator's `finally`.
- `patchAnthropicMessagesCreate` wraps `Messages.prototype.create` in a `Proxy`,
  so property reads still reach the mock behind it and a test can reconfigure it
  through the patched prototype. `patchBatchApi` assigns `op()`'s plain wrapper
  to `Batches` `create`, `retrieve` and `results` instead, so for those a test
  reconfigures the mock it captured before patching, or reaches it through
  `__wrappedFunction`.

### TypeScript Anthropic token accounting

- Anthropic reports `input_tokens` as fresh, uncached prompt only and bills the
  rest through `cache_read_input_tokens` and `cache_creation_input_tokens`.
  Weave's cost math subtracts those two from the prompt total, so the usage
  summary has to carry an inclusive `input_tokens`. `totalInputTokens()` in
  `integrations/anthropicUsage.ts` is where that sum lives, for this integration
  and for the Claude Agent SDK OTel tracer; it mirrors the Python
  `total_input_tokens()`.
- Only the summary is normalized. The provider's own `usage` object stays
  untouched, so the response the caller receives keeps Anthropic's own numbers.
- Streaming `message_delta` usage is cumulative, and every field except
  `output_tokens` is nullable. Skip the null ones, as the vendor's own client
  does, and overwrite rather than add — a delta carries the running total, not
  an increment.

### TypeScript custom type round trip

- `client.get()` rebuilds a `WeaveImage` from a `PIL.Image.Image` payload and a
  `WeaveAudio` from a `wave.Wave_read` one, downloading the stored file from
  `ref.projectId`, not the client's project.
- It also rebuilds a `Date` from a `datetime.datetime` payload, which stores no
  file: Python writes the ISO string inline into the record's `val`. A `Date`
  is a UTC instant with millisecond resolution, so the round trip keeps the
  moment but loses the original offset and truncates Python's microseconds. It
  reads whole-minute offsets only, so a timestamp from before its zone adopted
  one comes back as an `Invalid Date` (`Africa/Monrovia` ran on `-00:44:30`
  until 1972).
- `wave.Wave_read` is what this SDK writes, and what Python wrote until May 2025. Both store one `audio.wav` and no metadata file.
- Python now records every `Audio` and `wave.Wave_read` object as
  `weave.type_handlers.Audio.audio.Audio` with an extra `_metadata.json`,
  because `register()` in `weave/type_handlers/Audio/audio.py` puts the `Audio`
  serializer first and its `is_audio_instance` predicate also accepts
  `wave.Wave_read`.

### TypeScript GenAI Turn output

- The existing `Turn.record({messages: [...]})` path records input messages;
  Turn stores these separately from terminal `outputMessages`.
- Record a terminal agent result with
  `Turn.record({outputMessages: [...]})`; `Turn.end()` serializes it onto the
  `invoke_agent` span as `gen_ai.output.messages`.

### TypeScript GenAI span handles

- `Conversation`, `Turn`, `LLM`, `Tool`, and `SubAgent` emit canonical
  `invoke_agent`, `chat`, and `execute_tool` spans through
  `/agents/otel/v1/traces`.
- These spans go through the `BasicTracerProvider` that `genai/provider.ts`
  builds, never the OTel global registry. A processor that must see them belongs
  in that provider's `spanProcessors`, which is built lazily on the first span
  and rebuilt on a project switch — registering once from `init()` misses both.
- At a span's attribute limit OTel JS drops the _incoming_ attribute, where
  Python's `BoundedAttributes` evicts the oldest, so the two SDKs keep different
  halves of an overflowing set. The eval linker writes the pair eval results
  match on before its display-only attributes for that reason, and the op linker
  sits after it in the Node provider's array for the same reason. Registering the
  two linkers in opposite order is how both SDKs end up keeping the same half.
- For callback or generator integrations, create `Conversation`, `Turn`, and
  `LLM` in short `runIsolated()` scopes, then retain and pass explicit handles.
  `Tool` and `SubAgent` do not use ambient state.
- Keep response models on child `chat` spans; use `setAttributes()` for fields
  without typed `record()` methods.
- TypeScript `Usage.totalTokens` and Python `Usage.total_tokens` preserve an
  explicit provider-reported total as the Weave extension
  `gen_ai.usage.total_tokens`; do not derive it from the component counts.
  Python uses `None` for an absent total and preserves explicit zero.
- Every TypeScript GenAI span handle supports
  `recordError(error)` to mark a failure without ending the span; terminal
  failures can use `end({error})`. The SDK derives `error.type` from
  `error.name`. After `recordError()`, close with `end()` without passing the
  same error again.
- `Turn` and `SubAgent` are logical in-process `invoke_agent` spans: emit
  `SpanKind.INTERNAL` and do not set `gen_ai.provider.name`; provider identity
  belongs on child model spans.
- Record `invoke_agent` inputs and outputs through `Turn.record()` or
  `SubAgent.record()`. Keep `gen_ai.tool.*` attributes on `execute_tool` spans,
  not agent spans.
- The Claude Agent SDK integration keeps each `Tool` open until its matching
  `tool_result`.
- `Tool` accepts JSON-compatible arguments and results. It records strings
  as-is and serializes structured values for OTel attributes. Prefer
  `Tool.end({result, error})`; mutable `Tool.result` remains only for
  backward compatibility.
- Agent span list queries omit heavy message, tool-payload, and raw-span fields;
  use an `AgentSpansQueryReq` with `include_details=True` when validating stored
  span details.
- Parallel/background Claude Agent SDK `Agent` calls can emit an
  `async_launched` or `remote_launched` tool result before forwarded child
  messages, then finish via a `task_notification`. Keep one `SubAgent` keyed by
  tool-use ID across turn boundaries until that notification arrives.
- Record every background `task_notification` status on its `SubAgent` as
  `claude_agent_sdk.task.status` so `completed`, `failed`, and `stopped` remain
  distinguishable independently of standard `error.type` metadata.
- Route a forwarded assistant message to an already-open `SubAgent` before
  creating a `Turn`; background messages can arrive after the root result and
  must not create an empty root turn or consume the next pending input.
- For synchronous `Agent`/`Task` completion, read terminal output from the
  structured `SDKUserMessage.tool_use_result.content`; use the model-facing
  `tool_result` block content only as a compatibility fallback. Background
  completion output continues to come from `task_notification.summary`.
- Read a subagent's lifetime from the launch request (`run_in_background`, or
  `isolation: 'remote'`, which is always backgrounded) rather than inferring it
  from the result status — an unrecognized status must not downgrade it.
- Surviving a turn boundary is transitive: a background `SubAgent`'s open
  `Tool`s and nested `SubAgent`s survive with it. Closing a descendant early
  also drops it from the open map, so the next forwarded message re-creates it
  under the wrong `Turn`.
- Buffer a subagent's terminal state (and the timestamp it was observed) instead
  of ending the span on the spot: `SpanBase` only records an error through
  `end()`, and the span must close after its children. Pass the timestamp as
  `endTime` so the deferral doesn't inflate the duration.
- For streamed sessions, queue observed user inputs in FIFO order and close one
  `Turn` for each matching SDK `result`.
- Treat `Agent` and legacy `Task` tool calls as subagents keyed by tool-call ID,
  and preserve the caller's `forwardSubagentText` option.

### Claude Agent SDK streamed images

- Tap `AsyncIterable<SDKUserMessage>` prompts without consuming or cloning
  them; map text and base64/URL images to GenAI text, blob, and URI parts.
- Each user-to-result cycle is one root turn. Resumed queries share
  `session_id`, and long-lived streamed inputs queue turns in FIFO order.
- Treat `blob.content` as media/ref data exposed through `content_refs`, not
  prose.
- Run the example from `sdks/node`, use repository-relative fixtures, keep text
  and image sessions separate, and set both `tools` and `allowedTools`.

## Code Review & PR Guidelines

### PR Requirements

- Title format: `<type>(<scope>): <description>`, where `<type>` is one of
  `chore`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, `security`,
  `test`. A scope is **required** (`requireScope: true`) and CI validates it
  (`.github/workflows/pr.yaml`).
- **Pick the scope by which SDK/area the change touches:**
  - `weave_ts` — **required for ALL TypeScript / Node SDK changes** (anything
    under `sdks/node/`). Any PR that modifies the TS SDK must be marked
    `(weave_ts)`, e.g. `fix(weave_ts): ...`, `feat(weave_ts): ...`,
    `chore(weave_ts): ...`.
  - `weave` — the Python SDK and trace server (the default for `weave/…`
    changes), e.g. `fix(weave): ...`, `feat(weave): ...`, `chore(weave): ...`.
  - Other valid scopes (see `pr.yaml` for the authoritative list): `ui`, `app`,
    `dev`, `deps`, `inference`.
- If a single PR spans both the Python and TS SDKs, prefer splitting it; if that
  isn't practical, scope it to the SDK that carries the primary change and call
  out the other in the PR body.
- Provide detailed PR summaries including:
  - Purpose of changes
  - Testing performed
  - Any breaking changes
  - Related issues/PRs

### Pre-commit Checklist

1. Run lint
2. Ensure all tests pass
3. Update documentation if needed
4. Check for any breaking changes

### GitHub Actions Authentication

- Prefer native `${{ secrets.GITHUB_TOKEN }}` for repository-local workflow operations that only need the current repo.
- Use `actions/create-github-app-token@v3` with `vars.WANDBOT_3000_APP_ID` and `secrets.WANDBOT_3000_PRIVATE_KEY` for cross-repository access or bot pushes that must behave like app-authenticated writes.
- Do not introduce new GitHub PAT secrets in workflows unless there is no viable `GITHUB_TOKEN` or GitHub App alternative.

## Common Development Patterns

### Code Organization

- Python code follows standard module organization
- TypeScript/React components are organized by feature
- Shared utilities should be placed in appropriate common directories

### Error Handling

- Use appropriate error types from `weave.errors`
- Include meaningful error messages
- Add error handling tests

### OpenAI usage normalization

- OpenAI Responses and Chat Completions report `cache_write_tokens` under
  `usage.input_tokens_details` and `usage.prompt_tokens_details`, respectively.
  Normalize either field when present instead of parsing model names. The
  standard cost registry supplies each model's
  `cache_creation_input_token_cost`. Because `input_tokens` and `prompt_tokens`
  include `cached_tokens` and `cache_write_tokens`, an unmapped
  `cache_write_tokens` value is billed at the Input rate instead of the rate for
  cache writes.
- The OpenAI CI shard runs with `-m trace_server`; usage-normalization coverage
  must therefore come from client-backed pricing cases, not only standalone
  unit tests in `tests/integrations/openai/test_openai_sdk.py`.

### Integration Testing

- Since autopatching was removed from `weave.init()`, integration tests must explicitly patch their integrations
- Add a fixture with `autouse=True` at the top of each integration test file to enable patching
- Example pattern:
  ```python
  @pytest.fixture(autouse=True)
  def patch_integration() -> Generator[None, None, None]:
      patcher = get_integration_patcher()
      patcher.attempt_patch()
      yield
      patcher.undo_patch()
  ```
- Some integrations (like instructor) may need to patch multiple libraries

### Wrapping `fn` to change what an SDK receives

- An `on_input_handler` shapes only what gets recorded. To change the arguments
  that actually reach the vendor, wrap `fn` before `weave.op` sees it — see
  `_add_stream_options` (openai) and `_unbox_inputs` (google_genai).
- Such a wrapper must preserve the function's kind. `weave.op` dispatches on
  `inspect.iscoroutinefunction` / `isgeneratorfunction` / `isasyncgenfunction`,
  and `functools.wraps` carries none of them, so a plain wrapper around a
  `*_stream` method silently moves it off the streaming path.
- Values read out of a saved Weave object are subclasses of builtins
  (`box.BoxedStr`, `WeaveList`). A pydantic model with `from_attributes=True`
  and all-optional fields accepts a *subclass* as an attribute source and
  validates to an empty model, where a bare `str` would take its own branch — so
  the value vanishes without an error. `box.unbox` on the leaves is the fix;
  `WeaveList`/`WeaveDict` need no special case, they subclass `list`/`dict`.
- Unbox inside the wrapper, not earlier: `_create_call` captures the arguments
  before `resolve_fn` runs, so the recorded inputs keep their refs.
- `box.box` normalizes a datetime to UTC, so `unbox(box(naive))` comes back
  aware. Round-trip equality holds for what `box` produced, not for a naive
  input.

### Recording TypeSafe state without consuming it

- The TypeSafe integration encodes the state and questions for the span before
  the SDK sends them, and the answers before the caller reads them. A pydantic
  `Iterable[...]` field holds a lazy iterator that `model_dump(mode="json")`
  uses up, so `_jsonable()` checks values first and leaves that state, those
  questions or those answers off the span.

### Python Conversation Turn messages

- `Turn.messages` stores input messages, while `Turn.output_messages` stores
  the terminal agent response. `Turn.record(messages=..., output_messages=...)`
  replaces the two lists independently.
- `SubAgent` owns its input/output messages and originating tool-call
  arguments/result. Integrations populate them through `SubAgent.record()` so
  `_build_attrs()` applies `include_content` and PII redaction; do not write
  those content attributes directly with `set_attributes()`.
- `Tool`, `LLM`, `SubAgent`, and `Turn` expose `record_error(error)` to mark a
  failure without ending the span. It derives `error.type` from the exception;
  call `end()` separately. Context managers do both for escaping exceptions.
- Mypy requires explicit `return None` paths in functions annotated with
  `T | None`; bare `return` and implicit fallthrough trigger return-value
  errors.
- Python `Turn` spans are same-process `invoke_agent` operations and use OTel's
  default `SpanKind.INTERNAL`. Do not set `gen_ai.provider.name` on a `Turn`;
  set it on child `LLM`/`chat` spans, because one turn can use multiple
  providers.
- Keep streaming and batch paths aligned: `Turn._build_attrs()` must apply
  content gating and PII redaction to both lists before passing them to
  `invoke_agent_attributes()`, and `log_turn()` must accept both fields.
- The Python Claude Agent SDK integration taps async prompt iterables, queues
  user inputs in FIFO order, and closes one `Turn` for each `ResultMessage`.
- Keep its output adapters split by SDK contract: string `query()` and each
  `ClaudeSDKClient.receive_response()` use the linear single-turn tracer, while
  only standalone `query(AsyncIterable)` uses multi-result queue/lookahead logic.
- Standalone async-iterable queries can emit bootstrap `system/init` before the
  first prompt is consumed. Defer only that init for trace attribution; forward
  other output received without a pending query-triggering input without
  attaching it to the next turn, especially late background-task notifications.
  Correctly completing background subagents across results requires separate
  conversation-scoped task ownership.
- Name the corresponding test cases "string prompt" and "async-iterable
  prompt" rather than sync/async: both SDK entry points are asynchronous. Keep
  one-input success and pre/post-result failure assertions paired across them.
- SDK output can fail before the first message or between completed turns. Keep
  the submitted/pending input observable by ending its `Turn` through the
  exception path so the span records the error before the exception propagates.
- The Agents conversation tree renders recognized GenAI operations. Generic
  OTel spans with an empty `gen_ai.operation.name` remain stored and queryable
  through `agent_spans_query`, but are omitted from that visual tree; use a
  semantic marker span when a UI-visible trace regression is required.
- For spans with `ERROR` status, missing `error_type` and `status_message`
  fall back to the latest OTel `exception` event. Explicit `error.type` and
  status-message values take precedence, and handled exception events on
  non-error spans remain raw-only.
- Content spans with `ERROR` status emit a chat message even without text or
  reasoning so the conversation timeline retains the failure. Successful empty
  tool-calling steps remain omitted.
- Use the Trace tree view for parentage comparisons. The default flamegraph
  collapses overlapping siblings into synthetic groups, which can make flat
  and nested traces look deceptively similar; give live-example spans realistic
  duration and verify their stored parent IDs with `agent_spans_query`.

### Claude Agent SDK token accounting

- Anthropic reports Claude Agent SDK `input_tokens` as fresh, uncached input
  only. Weave usage requires an inclusive prompt total, with
  `cache_read_input_tokens` and `cache_creation_input_tokens` represented as
  subsets of `input_tokens`, because cost and cache-hit-rate rollups use that
  convention.
- Both Python tracing paths must normalize aggregate result usage through
  `weave/integrations/claude_agent_sdk/usage.py`. Keep the SDK's yielded
  `ResultMessage` and the calls-based root output unchanged; normalize the
  calls-based usage summary and the OTel span attributes consumed by Weave
  rollups.
- Regression coverage must exercise both the calls-based and OTel integrations
  with nonzero cache-read and cache-creation counts.
- The OTel-selected Claude Agent SDK path composes the Python GenAI
  `Conversation`, `Turn`, `LLM`, `Tool`, and `SubAgent` handles; it must not
  create raw OTel spans or call the low-level GenAI attribute builders itself.
  Use `set_attributes()` only for semantic fields the typed handles do not
  expose. The legacy calls-based path remains separate.
- Tap Python `AsyncIterable[dict]` prompts without consuming or cloning them.
  Map Claude text and base64/URL image blocks to GenAI text, blob, and URI
  parts; media payloads remain data for `content_refs`, not chat prose.
- Treat `Agent` and legacy `Task` tool calls as subagents keyed by tool-use ID.
  Route nested assistant messages and tools through `parent_tool_use_id`.
  Synchronous calls close on their matching tool result; background launch
  acknowledgements stay open until `task_notification`. Dispatch task events
  through `SystemMessage.subtype` and `data`, map `task_id` to tool-use ID from
  `task_started` / `task_progress`, and do not import typed task messages that
  are absent from older supported Claude Agent SDK versions.
- Start those subagents with `SubAgent.start(set_current=False)`, never
  `__enter__`. Parallel delegations close in completion order, and `end()`
  detaches through `ContextVar.reset`, so an out-of-LIFO close leaves the
  ambient OTel context pointing at an ended span — user code running between
  streamed messages would nest under it. Children nest either way, because
  `start_llm` / `start_tool` / `start_subagent` thread an explicit parent.
- Stream adapters can create child handles when work starts, then enter them
  with a normal `with` when the completion message arrives. Preserve logical
  timing with `LLM.started_at` and an explicit `Tool.started_at` instead of
  keeping contexts open with `ExitStack`.

### PII redaction primitives

- `SensitiveDataPolicy` is a closed `off` or `pii-v1` enum. Unknown values
  fail instead of falling back to a policy.

### Agent PII policy

- `GenAIOTelExportReq.sensitive_data_policy` is an internal, omittable,
  non-nullable field. Omission resolves to `off`.
- An authorized server route may set `pii-v1` from the owning organization's
  policy. Never populate the field from caller-controlled OTLP content or a
  process environment fallback.

### Documentation

- Update relevant docstrings for Python code
- Add JSDoc comments for TypeScript code
- Update this file when introducing new patterns or concepts

---

## Integration Patching

### Automatic Implicit Patching

Weave provides automatic implicit patching for all supported integrations using an import hook mechanism:

- **Automatic Patching**: Libraries are automatically patched regardless of when they are imported
- **Import Hook**: An import hook intercepts library imports and applies patches automatically
- **Explicit Patching**: Optional manual patching is still available for fine-grained control

Example:

```python
# Automatic patching - works regardless of import order!

# Option 1: Import before weave.init()
import openai
import weave
weave.init('my-project')  # OpenAI is automatically patched!

# Option 2: Import after weave.init()
import weave
weave.init('my-project')
import anthropic  # Automatically patched via import hook!

# Option 3: Explicit patching (optional)
import weave
weave.init('my-project')
weave.patch_openai()  # Manually patch if needed
```

### Available Patch Functions

All integrations have corresponding patch functions for explicit control: `patch_openai()`, `patch_anthropic()`, `patch_mistral()`, etc.

### Technical Implementation

The import hook uses Python's `sys.meta_path` to intercept imports and automatically apply patches when supported libraries are imported. This ensures seamless integration tracking without requiring users to manage import order or make explicit patch calls.

### Disabling Implicit Patching

If you prefer explicit control over which integrations are patched, you can disable implicit patching:

```python
# Via settings parameter
weave.init('my-project', settings={'implicitly_patch_integrations': False})

# Via environment variable
export WEAVE_IMPLICITLY_PATCH_INTEGRATIONS=false
```

When disabled, you must explicitly call patch functions like `weave.patch_openai()` to enable tracing for integrations.

## Bayes@N scorer inputs

`weave.BayesAtNScorer` lives under `weave.flow` so it needs no optional scorer dependencies. Its complete-cohort validation uses explicit question/trial IDs in each score payload. Use expanded dataset rows with `Evaluation(trials=1)`; the generic `trials` option repeats payloads without adding trial identity. The explicit `scorer_inputs` dictionary preserves the wrapped scorer's normal argument mapping, including reserved names. Preserve both ID types and this nested payload when changing this path.

# Requests to Humans

This section contains a list of questions, clarifications, or tasks that LLM agents wish to have humans complete.
If there is something that doesn't make sense architecturally, devex-wise, or product-wise, please update this file and the humans will take care of it.
Think of this as the reverse-task assignment - a place where you can communicate back to us.

- [ ] Add TypeScript testing guidelines
- [ ] Add `output_messages` to Python `Turn.record()` for parity with
      TypeScript `Turn.record({outputMessages: ...})`; the lower-level Python
      `invoke_agent_attributes()` builder already supports agent output.
- [ ] Repair the existing `pnpm run typecheck:examples` failures caused by
      OpenAI type drift in `examples/agent.ts`, `classesWithOps.ts`,
      `imageGeneration.ts`, `quickstart*.ts`, and `streamFunctionCalls.ts`.
- [ ] Isolate Node GenAI test exit hooks: a full in-band Jest run can register
      more than ten `beforeExit` listeners and flush queued test calls to the
      real trace server after teardown when developer W&B credentials are
      present, turning an otherwise-green run into a post-test failure.
- [ ] ...

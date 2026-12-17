import type {Tracer} from '@opentelemetry/api';
import {OTLPTraceExporter} from '@opentelemetry/exporter-trace-otlp-proto';
import {Resource} from '@opentelemetry/resources';
import {
  AlwaysOffSampler,
  BasicTracerProvider,
  BatchSpanProcessor,
  SimpleSpanProcessor,
  type SpanProcessor,
} from '@opentelemetry/sdk-trace-base';

import {getGlobalClient} from '../clientApi';
import {EvalLinkSpanProcessor} from '../evalLinkSpanProcessor';
import {OpLinkSpanProcessor} from '../opLinkSpanProcessor';
import {packageVersion} from '../utils/packageVersion';
import type {WeaveClient} from '../weaveClient';
import {getWandbConfigs} from '../wandb/settings';

import {WANDB_RESOURCE_ATTR} from './wandbResource';
import state from '../state';

const SDK_LANGUAGE = 'node';
const GENAI_OTLP_PATH = '/agents/otel/v1/traces';

// Standalone no-op provider for the "weave.init() not called" path. The
// `AlwaysOffSampler` makes every emitted span non-recording, so all
// downstream `span.set*` / `span.end` calls become cheap no-ops and nothing
// is ever exported. Kept separate from the OTel global registry so
// user-installed providers don't redirect our spans somewhere else.
const NOOP_PROVIDER = new BasicTracerProvider({
  sampler: new AlwaysOffSampler(),
});

/**
 * Returns the singleton Tracer for Weave-emitted GenAI spans.
 *
 * If `weave.init()` has not been called, a no-op tracer is returned and all
 * downstream API calls remain safe to invoke; spans are silently dropped.
 *
 * @param name Instrumentation library name. Use a stable identifier per
 *             emitter (e.g. `'weave-genai'`).
 */
export function getWeaveTracer(name: string): Tracer {
  const client = getGlobalClient();
  if (!client) {
    return NOOP_PROVIDER.getTracer(name, packageVersion);
  }
  return getOrBuildProvider(client).getTracer(name, packageVersion);
}

/**
 * Returns the live singleton TracerProvider, or `null` if no GenAI tracer
 * has been pulled yet. Used by the `flushOTel` / `beforeExit` paths.
 */
export function getWeaveTracerProvider(): BasicTracerProvider | null {
  return state.genAi.provider?.tracerProvider ?? null;
}

export function getUnreadDecisions() {
  return state.genAi.provider?.unreadDecisions;
}

/**
 * The project the cached provider routes to, or `null` if none is built yet.
 * Lets `init()` detect a project switch and decide to tear the provider down.
 */
export function getWeaveTracerProviderProjectId(): string | null {
  return state.genAi.provider?.projectId ?? null;
}

/**
 * Flush and drop the cached GenAI provider (if any). `shutdown()` force-flushes
 * then disposes; failures are best-effort. The next emitted span rebuilds a
 * fresh provider for the then-current client.
 */
export function shutdownWeaveTracerProvider(): void {
  const cached = state.genAi.provider;
  if (!cached) {
    return;
  }
  cached.unreadDecisions.forEach(end => end());
  void cached.tracerProvider.shutdown().catch(() => {
    // Nothing actionable if the old provider fails to drain; we're replacing it.
  });
  state.genAi.provider = null;
}

export function clearWeaveTracerProvider() {
  state.genAi.provider = null;
}

function getOrBuildProvider(client: WeaveClient): BasicTracerProvider {
  // Reuse the cached provider only while it targets the active project; a
  // project switch is torn down by init() before we get here.
  const cached = state.genAi.provider;
  if (cached && cached.projectId === client.projectId) {
    return cached.tracerProvider;
  }

  const resource = new Resource({
    [WANDB_RESOURCE_ATTR.WANDB_SDK_NAME]: 'weave',
    [WANDB_RESOURCE_ATTR.WANDB_SDK_VERSION]: packageVersion,
    [WANDB_RESOURCE_ATTR.WANDB_SDK_LANGUAGE]: SDK_LANGUAGE,
  });

  const tracerProvider = new BasicTracerProvider({
    resource,
    spanProcessors: [
      buildSpanProcessor(client),
      new EvalLinkSpanProcessor(getGlobalClient),
      new OpLinkSpanProcessor(getGlobalClient),
    ],
  });
  state.genAi.provider = {
    tracerProvider,
    projectId: client.projectId,
    unreadDecisions: new Set(),
  };
  registerBeforeExitHookOnce();
  return tracerProvider;
}

// Best-effort flush on process exit. Registered the first time a real
// provider is built, so processes that never use the GenAI surface don't pay
// the hook cost.
function registerBeforeExitHookOnce(): void {
  if (state.genAi.providerRegistered) {
    return;
  }
  state.genAi.providerRegistered = true;
  process.once('beforeExit', async () => {
    const cached = state.genAi.provider;
    if (!cached) {
      return;
    }
    try {
      cached.unreadDecisions.forEach(end => end());
      await cached.tracerProvider.shutdown();
    } catch {
      // If shutdown fails we have no good place to surface it — the
      // process is already on its way out.
    }
  });
}

function buildSpanProcessor(client: WeaveClient): SpanProcessor {
  const genai = client.settings.genai;
  const choice = genai.spanProcessor ?? 'batch';

  // Power-user override: the caller owns the full pipeline, including
  // exporter routing. Used by tests too (e.g. SimpleSpanProcessor wrapping
  // an InMemorySpanExporter).
  if (typeof choice !== 'string') {
    return choice;
  }

  const exporter = buildOtlpExporter(client);
  if (choice === 'simple') {
    return new SimpleSpanProcessor(exporter);
  }
  return new BatchSpanProcessor(exporter, genai.batchOptions);
}

// Private today. A user-supplied SpanProcessor (via
// settings.genai.spanProcessor) fully owns its own exporter and bypasses
// this one — fine for tests and for users who don't care about reaching
// the Weave Agents tab, but it leaves no clean path for "custom
// queue/retry logic AND spans land in Weave."
//
// If that use case shows up, expose this as `getWeaveOTLPExporter()` so
// callers can wrap-not-replace:
//
//   const exporter = weave.getWeaveOTLPExporter();
//   const processor = new MyCustomBatchProcessor(exporter, { ... });
//   await weave.init('entity/project', { genai: { spanProcessor: processor } });
//
// Not done now: nothing needs it, and widening the public API has support
// cost.
function buildOtlpExporter(client: WeaveClient): OTLPTraceExporter {
  const {apiKey} = getWandbConfigs();
  const url = `${client.traceServerApi.baseURL}${GENAI_OTLP_PATH}`;
  const authHeader = `Basic ${Buffer.from(`api:${apiKey}`).toString('base64')}`;
  return new OTLPTraceExporter({
    url,
    headers: {Authorization: authHeader, project_id: client.projectId},
  });
}

/// <reference lib="es2022" />

import {finishPendingDecisions} from '../genai/provider';
import type {Message} from '../genai/types';
import state from '../state';

type Item = Record<string, any>;

export const DECISIONS_CREATE = 'openai.decisions.create';

/** OTel gives the span-specific setting precedence over the general attribute limit. */
function attributeLimit(): number {
  const value =
    process.env.OTEL_SPAN_ATTRIBUTE_VALUE_LENGTH_LIMIT ??
    process.env.OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT;
  return Number(value) > 0 ? Number(value) : Infinity;
}

/** Read an own data property without running a user getter on the client's behalf. */
function field(obj: Item, key: string): any {
  const descriptor = Object.getOwnPropertyDescriptor(obj, key);
  return descriptor?.enumerable ? descriptor.value : undefined;
}

/** Reject iterators, accessors and custom serializers that tracing could consume or invoke. */
function plain(value: unknown): boolean {
  if (value === null || typeof value !== 'object') {
    return (
      value == null || ['number', 'boolean', 'string'].includes(typeof value)
    );
  }
  const proto = Object.getPrototypeOf(value);
  if (proto !== Object.prototype && proto !== Array.prototype && proto !== null)
    return false;
  return (
    !('toJSON' in value) &&
    !Object.getOwnPropertyDescriptor(value, Symbol.iterator) &&
    Object.entries(Object.getOwnPropertyDescriptors(value)).every(
      ([key, descriptor]) =>
        (descriptor.enumerable || (Array.isArray(value) && key === 'length')) &&
        'value' in descriptor &&
        plain(descriptor.value)
    )
  );
}

/** Omit an unsupported question set as a unit to preserve answer indexes and avoid unknown content. */
function questionsJson(value: unknown, limit: number): string | undefined {
  if (!Array.isArray(value) || !plain(value)) return;
  for (const q of value) {
    if (
      !['predicate', 'choice', 'score'].includes(q.type) ||
      Object.keys(q).some(
        k => !['name', 'type', 'instructions', 'choices', 'levels'].includes(k)
      ) ||
      (q.name !== undefined && typeof q.name !== 'string')
    )
      return;
    if (
      typeof q.instructions !== 'string' &&
      !(
        Array.isArray(q.instructions) &&
        q.instructions.every(
          (part: Item) =>
            part.type === 'input_text' &&
            typeof part.text === 'string' &&
            Object.keys(part).length === 2
        )
      )
    )
      return;
    for (const [kind, key, name] of [
      ['choice', 'choices', 'value'],
      ['score', 'levels', 'label'],
    ]) {
      if ((q[key] !== undefined) !== (q.type === kind)) return;
      if (
        q[key] !== undefined &&
        !(
          Array.isArray(q[key]) &&
          q[key].every(
            (option: Item) =>
              Object.keys(option).every(
                k => k === name || k === 'description'
              ) &&
              (typeof option[name] === 'string' ||
                (name === 'value' && typeof option[name] === 'boolean')) &&
              (option.description === undefined ||
                typeof option.description === 'string')
          )
        )
      )
        return;
    }
  }
  const encoded = JSON.stringify(value);
  if (encoded.length > limit) return;
  // The server re-encodes arrays with spaces after separators and ASCII escapes.
  const serverLength = JSON.stringify(value, null, 1)
    .replace(/,\n */g, ', ')
    .replace(/\n */g, '')
    .replace(/[^\x20-\x7e]/g, 'xxxxxx').length;
  return serverLength <= 262144 ? encoded : undefined;
}

/** Extract text for one role, excluding images and masking credential fields in JSON inputs. */
function texts(value: string | Item[], role: string): string[] {
  if (typeof value === 'string') return [value];
  return value.flatMap(part => {
    if (role === 'user' && part.type === 'input_json') {
      return [
        JSON.stringify(part.data, (key, value) => {
          const name = key.toLowerCase().replace(/[-_]/g, '');
          return name.endsWith('apikey') ||
            [
              'authheaders',
              'authorization',
              'password',
              'accesstoken',
              'clientsecret',
              'token',
              'refreshtoken',
              'secret',
              'privatekey',
              'cookie',
              'setcookie',
              'xauthtoken',
            ].includes(name)
            ? 'REDACTED'
            : value;
        }),
      ];
    }
    if (role === 'assistant' && part.type === 'refusal') {
      return typeof part.refusal === 'string' ? [part.refusal] : [];
    }
    const type = role === 'assistant' ? 'output_text' : 'input_text';
    return part.type === type && typeof part.text === 'string'
      ? [part.text]
      : [];
  });
}

/** Split instructions from chat history and keep tool calls paired with their results. */
function history(
  input: string | Item[],
  messages: Message[],
  instructions: string[]
): void {
  if (typeof input === 'string') {
    messages.push({role: 'user', parts: [{type: 'text', content: input}]});
    return;
  }
  for (const item of input) {
    const {type, role, call_id: id, name} = item;
    if (type === 'function_call' || type === 'custom_tool_call') {
      const args = type === 'function_call' ? item.arguments : item.input;
      if (
        typeof args !== 'string' ||
        typeof id !== 'string' ||
        typeof name !== 'string'
      )
        continue;
      messages.push({
        role: 'assistant',
        parts: [
          {type: 'tool_call', toolCallId: id, toolName: name, arguments: args},
        ],
      });
    } else if (
      type === 'function_call_output' ||
      type === 'custom_tool_call_output'
    ) {
      const output = texts(item.output, 'tool');
      if (typeof id === 'string' && output.length)
        messages.push({
          role: 'tool',
          parts: [
            {type: 'tool_result', toolCallId: id, result: output.join('')},
          ],
        });
    } else if (type === undefined || type === 'message') {
      const content = texts(item.content, role);
      if (role === 'system' || role === 'developer') {
        instructions.push(...content);
      } else if ((role === 'user' || role === 'assistant') && content.length) {
        messages.push({
          role,
          parts: content.map(text => ({type: 'text', content: text})),
        });
      }
    }
  }
}

/** Read the effective request after body overrides, subject to capture and attribute limits. */
export function decisionRequest(args: unknown[]) {
  const capture = !['0', 'false', 'off', 'no'].includes(
    process.env.OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT?.trim().toLowerCase() ??
      ''
  );
  const limit = attributeLimit();
  let model = '';
  const inputMessages: Message[] = [];
  const systemInstructions: string[] = [];
  let questions: string | undefined;
  try {
    const options = args[1] as Item | undefined;
    const body =
      options && 'then' in options
        ? undefined
        : options && 'body' in options
          ? field(options, 'body')
          : args[0];
    if (body && !('toJSON' in body)) {
      const requested = field(body, 'model');
      if (typeof requested === 'string') model = requested;
      if (capture) {
        const input = field(body, 'input');
        if (input !== undefined && plain(input))
          history(input, inputMessages, systemInstructions);
        questions = questionsJson(field(body, 'questions'), limit);
      }
    }
  } catch {
    inputMessages.length = 0;
    systemInstructions.length = 0;
  }
  if (Number.isFinite(limit)) {
    if (JSON.stringify(inputMessages).length > limit) inputMessages.length = 0;
    if (
      JSON.stringify(
        systemInstructions.map(content => ({type: 'text', content}))
      ).length > limit
    )
      systemInstructions.length = 0;
  }
  return {model, inputMessages, systemInstructions, questions, capture};
}

/** Serialize one complete answer array, preserving unnamed refusals and boolean choices. */
export function decisionOutput(answers: Item[]): Message[] {
  if (!Array.isArray(answers)) return [];
  for (const answer of answers) {
    if (!answer || (answer.name != null && typeof answer.name !== 'string'))
      return [];
    const fields = ['type', 'name'];
    if (answer.type === 'predicate') {
      fields.push('probability');
      if (typeof answer.probability !== 'number') return [];
    } else if (answer.type === 'choice' || answer.type === 'score') {
      fields.push(answer.type, 'confidence', 'probabilities');
      const choice = answer.type === 'choice';
      if (
        (choice
          ? !['string', 'boolean'].includes(typeof answer.choice)
          : typeof answer.score !== 'number') ||
        typeof answer.confidence !== 'number' ||
        !Array.isArray(answer.probabilities) ||
        answer.probabilities.some(
          (p: Item) =>
            !p ||
            typeof p.probability !== 'number' ||
            (choice
              ? !['string', 'boolean'].includes(typeof p.value)
              : typeof p.value !== 'number' || typeof p.label !== 'string') ||
            Object.keys(p).some(
              k =>
                k !== 'value' &&
                k !== 'probability' &&
                (choice || k !== 'label')
            )
        )
      )
        return [];
    } else if (answer.type !== 'refusal') return [];
    if (Object.keys(answer).some(key => !fields.includes(key))) return [];
  }
  const messages: Message[] = [
    {
      role: 'assistant',
      parts: [{type: 'text', content: JSON.stringify(answers)}],
    },
  ];
  const limit = attributeLimit();
  return !Number.isFinite(limit) || JSON.stringify(messages).length <= limit
    ? messages
    : [];
}

// Do not keep an ignored APIPromise alive just to finish its span.
const ignored = new FinalizationRegistry<() => void>(end => end());

/** Let a body reader or a flush finish an unread response exactly once. */
function waitForReader(finish: (body: Item, endTime?: number) => void) {
  if (!state.genAi.pendingDecisions) {
    state.genAi.pendingDecisions = new Set();
    // The provider's shutdown hook may belong to an older copy of Weave.
    process.prependOnceListener('beforeExit', () =>
      finishPendingDecisions(true)
    );
  }
  const pending = state.genAi.pendingDecisions;
  let headersAt: number | undefined;
  const claim = () => {
    ignored.unregister(end);
    return pending.delete(end);
  };
  const end = (shutdown = false) => {
    // Flush leaves in-flight requests alone. Shutdown retires the provider.
    if (!shutdown && headersAt === undefined) return;
    if (!claim()) return;
    try {
      // A flush or garbage collection can happen long after the response arrived.
      finish({}, headersAt);
    } catch {
      // An exporter failure must not interrupt shutdown.
    }
  };
  pending.add(end);
  return {
    claim,
    headers(promise: object) {
      if (!pending.has(end)) return;
      headersAt = performance.timeOrigin + performance.now();
      ignored.register(promise, end, end);
    },
    parse() {
      headersAt = undefined;
      ignored.unregister(end);
    },
  };
}

/**
 * Observe failures immediately, but parse only when the application reads the body.
 * An asResponse() call alone must leave the stream available to the caller.
 */
export function traceDecision(
  invoke: () => any,
  finish: (body: Item, endTime?: number) => void,
  fail: (error: unknown, closed: boolean) => void
): any {
  let promise;
  try {
    promise = invoke();
  } catch (error) {
    fail(error, false);
    throw error;
  }
  if (typeof promise?.asResponse !== 'function') {
    finish({});
    return promise;
  }
  const reader = waitForReader(finish);
  let parsed = false;
  const failure = (error: unknown) => {
    fail(error, !reader.claim());
  };
  // Only the caller chooses whether to consume the body, even after asResponse().
  promise
    .asResponse()
    .then(() => {
      if (!parsed) reader.headers(promise);
    }, failure)
    .catch(() => {
      // An exporter failure must not replace the SDK error.
    });
  const then = promise.then.bind(promise);
  for (const method of ['then', 'catch', 'finally', 'withResponse']) {
    const original = promise[method].bind(promise);
    promise[method] = (...args: unknown[]) => {
      if (!parsed) {
        parsed = true;
        reader.parse();
        then((body: Item) => {
          if (reader.claim()) finish(body ?? {});
        }, failure).catch(() => {
          // An exporter failure must not replace the SDK result or error.
        });
      }
      return original(...args);
    };
  }
  return promise;
}

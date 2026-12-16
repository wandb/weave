import type {Message} from '../genai/types';

type Item = Record<string, any>;

export const DECISIONS_CREATE = 'openai.decisions.create';

function attributeLimit(): number {
  const value =
    process.env.OTEL_SPAN_ATTRIBUTE_VALUE_LENGTH_LIMIT ??
    process.env.OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT;
  return Number(value) > 0 ? Number(value) : Infinity;
}

// A getter or toJSON may change what the client sends. Never run it for tracing.
function field(obj: Item, key: string): any {
  return Object.getOwnPropertyDescriptor(obj, key)?.value;
}

function plain(value: unknown): boolean {
  if (value === null || typeof value !== 'object') {
    return (
      value === null || ['number', 'boolean', 'string'].includes(typeof value)
    );
  }
  const proto = Object.getPrototypeOf(value);
  if (proto !== Object.prototype && proto !== Array.prototype && proto !== null)
    return false;
  return (
    !('toJSON' in value) &&
    !Object.getOwnPropertyDescriptor(value, Symbol.iterator) &&
    Object.values(Object.getOwnPropertyDescriptors(value)).every(
      descriptor => 'value' in descriptor && plain(descriptor.value)
    )
  );
}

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
    for (const [key, name] of [
      ['choices', 'value'],
      ['levels', 'label'],
    ]) {
      if (
        q[key] !== undefined &&
        !(
          Array.isArray(q[key]) &&
          q[key].every(
            (option: Item) =>
              Object.keys(option).every(
                k => k === name || k === 'description'
              ) &&
              ['string', 'boolean'].includes(typeof option[name]) &&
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

function texts(value: string | Item[]): string[] {
  if (typeof value === 'string') return [value];
  return value.flatMap(part => {
    if (part.type === 'input_text' || part.type === 'output_text')
      return [part.text];
    if (part.type === 'refusal') return [part.refusal];
    if (part.type === 'input_json') return [JSON.stringify(part.data)];
    return [];
  });
}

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
      const output = texts(item.output);
      if (output.length)
        messages.push({
          role: 'tool',
          parts: [
            {type: 'tool_result', toolCallId: id, result: output.join('')},
          ],
        });
    } else if (type === undefined || type === 'message') {
      const content = texts(item.content);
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
        if (plain(input)) history(input, inputMessages, systemInstructions);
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

export function decisionOutput(answers: Item[]): Message[] {
  if (
    !Array.isArray(answers) ||
    answers.some(
      answer =>
        !answer ||
        !['predicate', 'choice', 'score', 'refusal'].includes(answer.type) ||
        (answer.probabilities !== undefined &&
          !Array.isArray(answer.probabilities)) ||
        Object.keys(answer).some(
          key =>
            ![
              'type',
              'name',
              'probability',
              'choice',
              'score',
              'confidence',
              'probabilities',
            ].includes(key)
        ) ||
        answer.probabilities?.some(
          (p: Item) =>
            !p ||
            Object.keys(p).some(
              k => !['value', 'label', 'probability'].includes(k)
            )
        )
    )
  )
    return [];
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

// Observe the HTTP response before the caller can consume it. Awaiting the
// APIPromise itself here would take the body away from asResponse().
export function traceDecision(
  invoke: () => any,
  finish: (body: Item) => void,
  fail: (error: unknown) => void
): any {
  let promise;
  try {
    promise = invoke();
  } catch (error) {
    fail(error);
    throw error;
  }
  if (typeof promise?.asResponse !== 'function') {
    finish({});
    return promise;
  }
  const written = promise
    .asResponse()
    .then(async (response: Response) => {
      let body;
      try {
        body = await response.clone().json();
      } catch {
        // The original response is still available to the client.
      }
      finish(body ?? {});
    }, fail)
    .catch(() => {
      // An exporter failure must not replace the SDK result or its error.
    });
  for (const method of [
    'then',
    'catch',
    'finally',
    'withResponse',
    'asResponse',
  ]) {
    const original = promise[method].bind(promise);
    promise[method] = (...args: unknown[]) =>
      written.then(() => original(...args));
  }
  return promise;
}

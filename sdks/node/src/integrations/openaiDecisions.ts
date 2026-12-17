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
  const descriptor = Object.getOwnPropertyDescriptor(obj, key);
  return descriptor?.enumerable ? descriptor.value : undefined;
}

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

// Observe OpenAI's cached parser only when the caller requests parsed data.
// A raw-only read must leave the body available and finish at headers.
export function traceDecision(
  invoke: () => any,
  finish: (body: Item) => void,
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
  const then = promise.then.bind(promise);
  let mode: 'raw' | 'parsed' | undefined;
  let closed = false;
  let idle: ReturnType<typeof setTimeout> | undefined;
  let copy: ReadableStreamDefaultReader<Uint8Array> | undefined;
  // A caller may read a completed response later or ignore it altogether.
  // Capture a copy only while no reader is selected. Stop on raw cancellation.
  const readCopy = async (response: Response) => {
    copy = response.clone().body?.getReader();
    if (!copy) return {};
    const decoder = new TextDecoder();
    let bytes = 0;
    let text = '';
    for (;;) {
      const {done, value} = await copy.read();
      if (mode) return {};
      if (done) return JSON.parse(text + decoder.decode());
      bytes += value.byteLength;
      if (bytes >= 1024 * 1024) {
        // Stop buffering. A late reader supplies the result. Close an
        // abandoned request without output after 30 seconds.
        copy.cancel().catch(() => {});
        return new Promise<Item>(resolve => {
          idle = setTimeout(() => resolve({}), 30_000);
          idle.unref();
        });
      }
      text += decoder.decode(value, {stream: true});
    }
  };
  const failure = (error: unknown) => {
    // HTTP errors can reach the raw reader before the parsed reader.
    // A later parse can also reject after headers were already returned.
    fail(error, closed);
    closed = true;
  };
  const observe = (read: typeof mode, raw?: Promise<Response>) => {
    const success = async (body: Item) => {
      if (closed || read !== mode) return;
      if (!read) {
        try {
          body = await readCopy(body as Response);
        } catch (error) {
          if (!mode) failure(error);
          return;
        }
        if (mode) return;
      }
      closed = true;
      finish(read === 'raw' ? {} : (body ?? {}));
    };
    const observed = raw ? raw.then(success, failure) : then(success, failure);
    observed.catch(() => {
      // An exporter failure must not replace the SDK result or error.
    });
  };
  observe(undefined, promise.asResponse());
  for (const method of [
    'then',
    'catch',
    'finally',
    'withResponse',
    'asResponse',
  ]) {
    const original = promise[method].bind(promise);
    promise[method] = (...args: unknown[]) => {
      const raw = method === 'asResponse' ? original(...args) : undefined;
      const read = raw ? 'raw' : 'parsed';
      if (mode !== 'parsed' && mode !== read) {
        mode = read;
        clearTimeout(idle);
        copy?.cancel().catch(() => {});
        observe(read, raw);
      }
      return raw ?? original(...args);
    };
  }
  return promise;
}

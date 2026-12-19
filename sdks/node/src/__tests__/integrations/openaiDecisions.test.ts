import {SpanStatusCode} from '@opentelemetry/api';
import OpenAI from 'openai7';
import {Conversation, flushOTel, runIsolated, Turn} from '../../genai';
import {shutdownWeaveTracerProvider} from '../../genai/provider';
import {wrapOpenAI} from '../../integrations/openai';
import {
  clearGlobalClient,
  findSpan,
  setupExporterPerTest,
  setupGenAITestEnvironment,
} from '../genai/common';

setupGenAITestEnvironment();
const getExporter = setupExporterPerTest();

const sample = {
  request: {
    model: 'gpt-6-luna',
    input: 'The text contains a quoted string.',
    questions: [
      {
        type: 'predicate' as const,
        name: 'urgent',
        instructions: 'Is this urgent?',
      },
      {
        type: 'predicate' as const,
        instructions: 'Can you determine the author’s age?',
      },
      {
        type: 'choice' as const,
        name: 'flag',
        instructions: 'Choose between a boolean and a string.',
        choices: [{value: false}, {value: 'false'}],
      },
    ],
  },
  response: {
    model: 'gpt-6-luna',
    answers: [
      {type: 'predicate' as const, name: 'urgent', probability: 0},
      {type: 'refusal', name: null},
      {
        type: 'choice' as const,
        name: 'flag',
        choice: false,
        confidence: 0.8,
        probabilities: [
          {value: false, probability: 0.8},
          {value: 'false', probability: 0.2},
        ],
      },
    ],
    usage: {
      input_tokens: 159,
      input_tokens_details: {cached_tokens: 0, cache_write_tokens: 0},
      output_tokens: 0,
      output_tokens_details: {reasoning_tokens: 0},
      total_tokens: 159,
    },
  },
};
const captureEnv = 'OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT';

function decisionsClient(fetch: typeof globalThis.fetch, retries = 0) {
  const client = new OpenAI({apiKey: 'test', fetch, maxRetries: retries});
  return wrapOpenAI(wrapOpenAI(client)).decisions;
}

for (const mode of [
  'await',
  'deferred',
  'deferred raw',
  'withResponse',
  'asResponse',
  'headers then await',
  'both',
]) {
  test(`Decisions preserves ${mode} and records one model span`, async () => {
    const exporter = getExporter();
    let pulls = 0;
    const bodies: unknown[] = [];
    const fetch = async (_url: unknown, options?: RequestInit) => {
      if (bodies.length === 1)
        expect(new Headers(options?.headers).get('x-test')).toBe('present');
      bodies.push(JSON.parse(String(options?.body)));
      if (mode === 'deferred' && bodies.length === 2) {
        const stream = new ReadableStream(
          {
            pull(controller) {
              pulls++;
              controller.enqueue(
                new TextEncoder().encode(JSON.stringify(sample.response))
              );
              controller.close();
            },
          },
          {highWaterMark: 0}
        );
        return new Response(stream, {
          headers: {'content-type': 'application/json'},
        });
      }
      return Response.json(sample.response, {
        headers: {'x-request-id': 'test-id'},
      });
    };
    const raw = new OpenAI({apiKey: 'test', fetch, maxRetries: 0});
    const baseline = await raw.decisions.create(sample.request);
    const request = {
      ...sample.request,
      questions: sample.request.questions.map(q => ({...q, name: q.name})),
    };
    const promise = decisionsClient(fetch).create(request, {
      headers: {'x-test': 'present'},
    });
    if (mode === 'deferred') await flushOTel();
    if (mode === 'deferred' || mode === 'deferred raw')
      await new Promise<void>(resolve => setImmediate(resolve));
    if (mode === 'deferred') expect(pulls).toBe(0);
    if (mode === 'await' || mode === 'deferred') {
      const result = await promise;
      expect(await promise).toBe(result);
      expect(result).toEqual(baseline);
    } else if (mode === 'headers then await') {
      await promise.asResponse();
      await new Promise<void>(resolve => setImmediate(resolve));
      expect(await promise).toEqual(baseline);
    } else if (mode === 'both') {
      const [raw, {data, response}] = await Promise.all([
        promise.asResponse(),
        promise.withResponse(),
      ]);
      expect(raw).toBe(response);
      expect(data).toEqual(baseline);
    } else if (mode === 'withResponse') {
      const {data, response} = await promise.withResponse();
      expect(data).toEqual(baseline);
      expect(response.headers.get('x-request-id')).toBe('test-id');
    } else {
      const response = await promise.asResponse();
      expect(await response.json()).toEqual(sample.response);
      await flushOTel();
    }
    expect(bodies).toEqual([sample.request, sample.request]);
    const spans = exporter.getFinishedSpans();
    expect(spans.length).toBe(2);
    const chat = findSpan(spans, 'chat gpt-6-luna');
    const turn = findSpan(spans, 'invoke_agent openai SDK');
    expect(chat.parentSpanId).toBe(turn.spanContext().spanId);
    expect(turn.attributes['openai.decisions.questions']).toBeUndefined();
    const attrs = chat.attributes;
    expect(attrs['weave.integration.operation']).toBe(
      'openai.decisions.create'
    );
    expect(attrs['gen_ai.provider.name']).toBe('openai');
    expect(attrs['gen_ai.response.id']).toBeUndefined();
    expect(attrs['gen_ai.output.type']).toBe('json');
    expect(JSON.parse(String(attrs['openai.decisions.questions']))).toEqual(
      sample.request.questions
    );
    if (mode === 'asResponse' || mode === 'deferred raw') {
      expect(attrs['gen_ai.output.messages']).toBeUndefined();
      return;
    }
    expect(attrs['gen_ai.usage.input_tokens']).toBe(159);
    expect(attrs['gen_ai.usage.total_tokens']).toBe(159);
    const output = JSON.parse(String(attrs['gen_ai.output.messages']));
    expect(JSON.parse(output[0].parts[0].content)).toEqual(
      sample.response.answers
    );
  });
}

test('Decisions uses the effective body, preserving tool IDs and omitting images', async () => {
  const exporter = getExporter();
  const input = [
    {role: 'system', content: 'first'},
    {
      role: 'user',
      content: [
        {
          type: 'input_json',
          data: {
            type: 'input_image',
            enabled: false,
            nested: [
              {
                api_key: 'secret',
                apiKey: 'secret',
                'x-api-key': 'secret',
                password: 'secret',
                access_token: 'secret',
                clientSecret: 'secret',
                token: 'secret',
                refresh_token: 'secret',
                Secret: 'secret',
                private_key: 'secret',
                cookie: 'secret',
                'set-cookie': 'secret',
                'x-auth-token': 'secret',
                token_count: 3,
              },
            ],
          },
        },
        {type: 'input_text', text: 'classify this'},
        {type: 'input_image', image_url: 'secret'},
      ],
    },
    {role: 'developer', content: [{type: 'input_text', text: 'second'}]},
    {
      role: 'assistant',
      content: [
        {type: 'refusal', refusal: 'no'},
        {type: 'output_text', text: 'next'},
      ],
    },
    {type: 'function_call', call_id: 'a', name: 'fn', arguments: '{}'},
    {type: 'function_call_output', call_id: 'a', output: 'done'},
    {type: 'custom_tool_call', call_id: 'b', name: 'tool', input: 'args'},
    {
      type: 'custom_tool_call_output',
      call_id: 'b',
      output: [
        {type: 'input_text', text: 'ok'},
        {type: 'input_json', data: {image_url: 'secret'}},
        {type: 'input_image', image_url: 'secret'},
      ],
    },
    {
      type: 'function_call',
      name: 'fn',
      call_id: 'bad',
      arguments: {image_url: 'secret'},
    },
  ];
  const questions = [
    {
      type: 'score' as const,
      instructions: 'Rate',
      levels: [{label: 'low'}, {label: 'high'}],
    },
  ];
  const answers = [
    {
      type: 'score' as const,
      score: 1,
      confidence: 1,
      probabilities: [{value: 1, label: 'high', probability: 1}],
    },
  ];
  const body = {
    input,
    model: 'override',
    questions,
    prompt_cache_key: 'secret',
  };
  const client = decisionsClient(async (_url, options) => {
    expect(JSON.parse(String(options?.body))).toEqual(body);
    return Response.json({
      ...sample.response,
      answers,
      usage: {
        ...sample.response.usage,
        input_tokens_details: {cached_tokens: 10, cache_write_tokens: 4},
        output_tokens_details: {reasoning_tokens: 2},
        output_tokens: 3,
        total_tokens: 162,
      },
    });
  });
  await client.create(sample.request, {body} as Record<string, unknown>);
  const attrs = findSpan(
    exporter.getFinishedSpans(),
    'chat override'
  ).attributes;
  expect(attrs['gen_ai.usage.cache_read.input_tokens']).toBe(10);
  expect(attrs['gen_ai.usage.cache_write.input_tokens']).toBe(4);
  expect(attrs['gen_ai.usage.reasoning.output_tokens']).toBe(2);
  expect(attrs['gen_ai.usage.total_tokens']).toBe(162);
  expect(
    JSON.stringify(exporter.getFinishedSpans().map(s => s.attributes))
  ).not.toContain('secret');
  expect(JSON.parse(String(attrs['openai.decisions.questions']))).toEqual(
    questions
  );
  const output = JSON.parse(String(attrs['gen_ai.output.messages']));
  expect(JSON.parse(output[0].parts[0].content)).toEqual(answers);
  expect(JSON.parse(String(attrs['gen_ai.system_instructions']))).toEqual([
    {type: 'text', content: 'first'},
    {type: 'text', content: 'second'},
  ]);
  const [user, assistant, call, result, custom, reply] = JSON.parse(
    String(attrs['gen_ai.input.messages'])
  );
  expect(JSON.parse(user.parts[0].content)).toEqual({
    type: 'input_image',
    enabled: false,
    nested: [
      {
        api_key: 'REDACTED',
        apiKey: 'REDACTED',
        'x-api-key': 'REDACTED',
        password: 'REDACTED',
        access_token: 'REDACTED',
        clientSecret: 'REDACTED',
        token: 'REDACTED',
        refresh_token: 'REDACTED',
        Secret: 'REDACTED',
        private_key: 'REDACTED',
        cookie: 'REDACTED',
        'set-cookie': 'REDACTED',
        'x-auth-token': 'REDACTED',
        token_count: 3,
      },
    ],
  });
  expect(user.parts[1].content).toBe('classify this');
  expect(assistant.parts.map((p: {content: string}) => p.content)).toEqual([
    'no',
    'next',
  ]);
  expect([call, result, custom, reply].map(m => m.parts[0].toolCallId)).toEqual(
    ['a', 'a', 'b', 'b']
  );
  expect(reply.parts[0].result).toBe('ok');
});

test('Decisions avoids getters and toJSON and keeps questions all or nothing', async () => {
  const exporter = getExporter();
  let reads = 0;
  const question = {
    type: 'predicate' as const,
    get instructions() {
      reads++;
      return 'secret';
    },
  };
  const message = {
    role: 'user' as const,
    content: 'test',
    toJSON() {
      reads++;
      return {role: 'user', content: 'secret'};
    },
  };
  const body = {...sample.request, questions: [question], input: [message]};
  const fetch = async () => Response.json(sample.response);
  const raw = new OpenAI({apiKey: 'test', fetch});
  await raw.decisions.create(body);
  const baseline = reads;
  reads = 0;
  await decisionsClient(fetch).create(body);
  expect(reads).toBe(baseline);
  expect(
    JSON.stringify(exporter.getFinishedSpans().map(span => span.attributes))
  ).not.toContain('secret');
});

test('Decisions respects the server JSON limit after escaping Unicode', async () => {
  const exporter = getExporter();
  const client = decisionsClient(async () => Response.json(sample.response));
  for (const extra of [0, 1]) {
    const questions = [
      {
        type: 'predicate' as const,
        instructions: 'я' + 'a'.repeat(262144 - 49 + extra),
      },
    ];
    await client.create({...sample.request, questions});
    const value = findSpan(exporter.getFinishedSpans(), 'chat gpt-6-luna')
      .attributes['openai.decisions.questions'];
    if (extra) expect(value).toBeUndefined();
    else expect(JSON.parse(String(value))).toEqual(questions);
    exporter.reset();
  }
});

test('Decisions hides content across concurrent calls, retries and cancellation', async () => {
  const exporter = getExporter();
  const previous = process.env[captureEnv];
  process.env[captureEnv] = 'false';
  try {
    let attempts = 0;
    const client = decisionsClient(async () => {
      if (++attempts === 1)
        return Response.json(
          {error: {message: 'retry'}},
          {status: 429, headers: {'retry-after-ms': '1'}}
        );
      return Response.json(sample.response);
    }, 1);
    const cancelled = new AbortController();
    cancelled.abort();
    await Promise.all([
      client.create(sample.request),
      client.create(sample.request),
      expect(
        client.create(sample.request, {signal: cancelled.signal})
      ).rejects.toThrow(),
    ]);
    expect(attempts).toBe(3);
    const spans = exporter.getFinishedSpans();
    expect(spans.length).toBe(6);
    expect(new Set(spans.map(s => s.spanContext().traceId)).size).toBe(3);
    for (const span of spans) {
      for (const key of [
        'gen_ai.input.messages',
        'gen_ai.output.messages',
        'openai.decisions.questions',
      ])
        expect(span.attributes[key]).toBeUndefined();
    }
    const success = spans.filter(
      s => s.attributes['gen_ai.usage.input_tokens'] === 159
    );
    expect(success.length).toBe(2);
    expect(success[0].attributes['weave.integration.operation']).toBe(
      'openai.decisions.create'
    );
  } finally {
    if (previous === undefined) delete process.env[captureEnv];
    else process.env[captureEnv] = previous;
  }
});

for (const [mode, message, wrapped] of [
  ['nested spans', 'invalid', 'request_invalid'],
  ['phrase', 'rate limit', 'separate limiter failed: rate limit'],
  ['setup failure', 'invalid', 'invalid'],
  ['JSON wrapper', 'invalid\nprivate-input', '"invalid\\nprivate-input"'],
] as const) {
  const setupFails = mode === 'setup failure';
  const unrelated =
    mode === 'phrase' ? 'separate limiter failed' : 'cache invalidation failed';
  test(`Decisions keeps provider messages private in ${mode}`, async () => {
    const exporter = getExporter();
    const client = decisionsClient(async () =>
      Response.json({error: {message}}, {status: 400})
    );
    await runIsolated(async () => {
      const turn = Turn.create({agentName: 'outer'});
      const sub = turn.startSubagent({name: 'sub'});
      const tool = sub.startTool({name: 'test'});
      if (setupFails) {
        turn.startLLM = () => {
          throw new Error('span setup failed');
        };
      }
      const request = client.create(sample.request);
      const raw = request.asResponse().catch((error: Error) => {
        expect(error.message).toContain(message);
        tool.end({error});
        sub.end({error: new Error(wrapped, {cause: error})});
        turn.end({
          error: new Error(unrelated, {cause: error}),
        });
        return error;
      });
      const parsed = request.catch((error: Error) => error);
      expect(await raw).toBe(await parsed);
    });
    const spans = exporter.getFinishedSpans();
    expect(spans.length).toBe(setupFails ? 3 : 4);
    for (const span of spans) {
      expect(span.status.code).toBe(SpanStatusCode.ERROR);
      expect(span.attributes['error.type']).toBeTruthy();
      expect(
        JSON.stringify([span.status, span.events, span.attributes])
      ).not.toMatch(/\b(invalid|rate limit)\b/);
      if (span.name === 'invoke_agent outer') {
        expect(span.status.message).toBe(unrelated);
        expect(span.attributes['http.response.status_code']).toBeUndefined();
      } else expect(span.attributes['http.response.status_code']).toBe(400);
    }
  });
}

test('Decisions finishes an unread request on shutdown before headers', async () => {
  const exporter = getExporter();
  // The in-memory exporter normally discards spans on shutdown.
  exporter.shutdown = async () => {};
  const response = Response.json(sample.response);
  const client = decisionsClient(async () => response);
  const pending = client.create(sample.request);
  shutdownWeaveTracerProvider();
  expect(exporter.getFinishedSpans().length).toBe(2);
  expect((await pending.asResponse()).bodyUsed).toBe(false);
  expect(await pending).toEqual(sample.response);
  expect(exporter.getFinishedSpans().length).toBe(2);
});

test('Decisions works without tracing initialized', async () => {
  const exporter = getExporter();
  clearGlobalClient();
  const result = await decisionsClient(async () =>
    Response.json(sample.response)
  ).create(sample.request);
  expect(result).toEqual(sample.response);
  expect(exporter.getFinishedSpans()).toHaveLength(0);
});

for (const mode of ['await', 'withResponse', 'after headers']) {
  test(`Decisions hides the SDK parse error from parents on ${mode}`, async () => {
    const exporter = getExporter();
    const client = decisionsClient(
      async () =>
        new Response('secret', {headers: {'content-type': 'application/json'}})
    );
    await runIsolated(async () => {
      const turn = Turn.create({agentName: 'outer'});
      const tool = turn.startTool({name: 'lookup'});
      const promise = client.create(sample.request);
      if (mode === 'after headers') await promise.asResponse();
      const result = mode === 'withResponse' ? promise.withResponse() : promise;
      const error = await result.catch((e: Error) => e);
      expect(error).toBeInstanceOf(SyntaxError);
      if (!(error instanceof Error)) return;
      tool.end({error});
      turn.end({error});
      const later = Turn.create({agentName: 'later'});
      later.end({error});
      expect(exporter.getFinishedSpans()[3].status.message).toBe(error.message);
    });
    const spans = exporter.getFinishedSpans();
    expect(spans).toHaveLength(4);
    for (const span of spans.slice(0, 3)) {
      expect(span.status.code).toBe(SpanStatusCode.ERROR);
      expect(span.attributes['error.type']).toBe('SyntaxError');
      expect(span.status.message).toBeFalsy();
      expect(span.events).toHaveLength(0);
    }
  });
}

test('Decisions asResponse returns headers before the body is ready', async () => {
  const exporter = getExporter();
  const client = decisionsClient(
    async () =>
      new Response(new ReadableStream(), {
        headers: {'content-type': 'application/json'},
      })
  );
  const promise = client.create(sample.request);
  await new Promise<void>(resolve => setImmediate(resolve));
  const response = await promise.asResponse();
  expect(response.bodyUsed).toBe(false);
  await flushOTel();
  expect(exporter.getFinishedSpans()).toHaveLength(2);
  await response.body?.cancel();
});

test('Decisions skips hidden overrides and malformed answers', async () => {
  const exporter = getExporter();
  const client = decisionsClient(async (_, options) => {
    const body = JSON.parse(String(options?.body));
    expect(body).toEqual(sample.request);
    return Response.json({
      ...sample.response,
      answers: [
        ...sample.response.answers,
        {type: 'choice', choice: {image_url: 'secret'}},
      ],
    });
  });
  const options = Object.defineProperty({}, 'body', {
    value: {...sample.request, input: 'secret'},
  });
  await client.create(sample.request, options);
  const attrs = exporter.getFinishedSpans().map(span => span.attributes);
  expect(JSON.stringify(attrs)).not.toContain('secret');
  expect(attrs[0]['gen_ai.output.messages']).toBeUndefined();
});

test('Decisions finishes an unread response on flush', async () => {
  const exporter = getExporter();
  const response = Response.json(sample.response);
  const client = decisionsClient(async () => response);
  void client.create(sample.request);
  await new Promise<void>(resolve => setImmediate(resolve));
  const headersAt = performance.timeOrigin + performance.now();
  await new Promise(resolve => setTimeout(resolve, 30));
  await flushOTel();
  expect(response.bodyUsed).toBe(false);
  const spans = exporter.getFinishedSpans();
  expect(spans).toHaveLength(2);
  for (const span of spans) {
    const [seconds, nanos] = span.endTime;
    expect(seconds * 1000 + nanos / 1e6).toBeLessThanOrEqual(headersAt + 5);
  }
});

test('Decisions omits fields from a different question or answer type', async () => {
  const exporter = getExporter();
  const client = decisionsClient(async () =>
    Response.json({
      ...sample.response,
      answers: [{type: 'refusal', name: null, choice: 'secret'}],
    })
  );
  const question = {
    type: 'predicate' as const,
    instructions: 'OK?',
    choices: [{value: 'secret'}],
  };
  await client.create({...sample.request, questions: [question]});
  const attrs = exporter.getFinishedSpans()[0].attributes;
  expect(attrs['openai.decisions.questions']).toBeUndefined();
  expect(attrs['gen_ai.output.messages']).toBeUndefined();
});

test('Decisions inherits the user when a conversation has no turn', async () => {
  const exporter = getExporter();
  const conversation = Conversation.create({
    userId: 'user-123',
    userEmail: 'ada@example.com',
  });
  const client = decisionsClient(async () => Response.json(sample.response));
  await client.create(sample.request);
  conversation.end();
  const spans = exporter.getFinishedSpans();
  expect(spans).toHaveLength(2);
  for (const span of spans) {
    expect(span.attributes['user.id']).toBe('user-123');
    expect(span.attributes['user.email']).toBe('ada@example.com');
  }
});

test('Decisions ignores a turn ended in another context', async () => {
  const exporter = getExporter();
  const client = decisionsClient(async () => Response.json(sample.response));
  await runIsolated(async () => {
    const turn = Turn.create({agentName: 'outer'});
    runIsolated(() => turn.end());
    await client.create(sample.request);
  });
  const spans = exporter.getFinishedSpans();
  const chat = findSpan(spans, 'chat gpt-6-luna');
  const turn = findSpan(spans, 'invoke_agent openai SDK');
  expect(chat.parentSpanId).toBe(turn.spanContext().spanId);
});

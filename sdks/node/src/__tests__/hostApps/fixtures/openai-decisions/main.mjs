import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import OpenAI from 'openai';
import * as weave from 'weave';

const spans = [];
const expected = ['chat gpt-6-luna', 'invoke_agent openai SDK'];
let atShutdown;
const client = await weave.init(process.env.WANDB_PROJECT, {
  genai: {
    spanProcessor: {
      onStart() {},
      onEnd(span) {
        spans.push(span.name);
      },
      async forceFlush() {},
      async shutdown() {
        atShutdown = spans.splice(0);
      },
    },
  },
});

const require = createRequire(import.meta.url);
const cjs = require('weave');
const options = {
  apiKey: 'test',
  fetch: async () =>
    Response.json({
      model: 'gpt-6-luna',
      answers: [{type: 'predicate', probability: 1}],
    }),
};
const request = {
  model: 'gpt-6-luna',
  input: 'Ticket',
  questions: [{type: 'predicate', instructions: 'Urgent?'}],
};
for (const [Client, wrap] of [
  [OpenAI, weave.wrapOpenAI],
  [require('openai'), cjs.wrapOpenAI],
]) {
  const auto = new Client(options);
  for (const openai of [auto, wrap(auto)]) {
    await openai.decisions.create(request);
    assert.deepEqual(spans.splice(0), expected);
  }
}
await client.waitForBatchProcessing();

// The provider must receive unread spans before its shutdown hook runs.
void new OpenAI(options).decisions.create(request);
process.once('exit', () => assert.deepEqual(atShutdown, expected));

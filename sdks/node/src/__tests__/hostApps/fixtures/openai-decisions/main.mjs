import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import OpenAI from 'openai';
import * as weave from 'weave';

const spans = [];
const client = await weave.init(process.env.WANDB_PROJECT, {
  genai: {
    spanProcessor: {
      onStart() {},
      onEnd(span) {
        spans.push(span.name);
      },
      async forceFlush() {},
      async shutdown() {},
    },
  },
});

const require = createRequire(import.meta.url);
const cjs = require('weave');
for (const [Client, wrap] of [
  [OpenAI, weave.wrapOpenAI],
  [require('openai'), cjs.wrapOpenAI],
]) {
  const auto = new Client({
    apiKey: 'test',
    fetch: async () =>
      Response.json({
        model: 'gpt-6-luna',
        answers: [{type: 'predicate', probability: 1}],
      }),
  });
  for (const openai of [auto, wrap(auto)]) {
    await openai.decisions.create({
      model: 'gpt-6-luna',
      input: 'Ticket',
      questions: [{type: 'predicate', instructions: 'Urgent?'}],
    });
    assert.deepEqual(spans.splice(0), [
      'chat gpt-6-luna',
      'invoke_agent openai SDK',
    ]);
  }
}
await client.waitForBatchProcessing();

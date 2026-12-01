import assert from 'node:assert/strict';
import OpenAI from 'openai';

const client = new OpenAI({
  apiKey: process.env.NEXUSAI_TEST_API_KEY,
  baseURL: `${process.env.NEXUSAI_TEST_BASE_URL}/v1`,
  maxRetries: 0,
  timeout: 8000,
});

const models = await client.models.list();
assert(models.data.some((model) => model.id === 'qwen3:1.7b'));

const completion = await client.chat.completions.create({
  model: 'qwen3:1.7b',
  messages: [{ role: 'system', content: 'Use one short sentence.' }, { role: 'user', content: 'Say hello.' }],
  temperature: 0.1,
  max_tokens: 8,
});
assert.equal(completion.choices[0].message.content, 'Mock provider reply');
assert.equal(completion.usage?.total_tokens, 7);

const stream = await client.chat.completions.create({
  model: 'qwen3:1.7b',
  messages: [{ role: 'user', content: 'Stream hello.' }],
  stream: true,
  max_tokens: 8,
});
let output = '';
for await (const chunk of stream) output += chunk.choices[0]?.delta?.content ?? '';
assert.equal(output, 'Mock stream');
console.log('OpenAI TypeScript SDK mock integration passed: models, non-streaming, streaming');

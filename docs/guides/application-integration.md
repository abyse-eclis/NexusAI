# Application Integration

NexusAI exposes a local OpenAI-compatible chat API. The default base URL is
`http://127.0.0.1:8000/v1`; verify it in Settings if the gateway uses another port.
Create an application and an inference-scoped API key in NexusAI, then store that
key in the calling application's local secret manager or environment. The full key
is displayed only once. Do not use the admin bootstrap key in an application.

The initial aliases `local-text-fast` and `local-text-quality` are only usable when
they exist in the model registry and point to installed models. Otherwise use the
native ID returned by `GET /v1/models`. No cloud fallback is performed.

## cURL

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer $NEXUSAI_APP_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"local-text-fast","messages":[{"role":"user","content":"Hello"}],"max_tokens":32}'
```

For Server-Sent Events, add `"stream":true` to the JSON body and use `curl -N`.

## Python with the official OpenAI SDK

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key=os.environ["NEXUSAI_APP_KEY"],
)
response = client.chat.completions.create(
    model="local-text-fast",
    messages=[{"role": "user", "content": "Hello"}],
    max_tokens=32,
)
print(response.choices[0].message.content)
```

## JavaScript

```js
const response = await fetch("http://127.0.0.1:8000/v1/chat/completions", {
  method: "POST",
  headers: {
    Authorization: `Bearer ${process.env.NEXUSAI_APP_KEY}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "local-text-fast",
    messages: [{ role: "user", content: "Hello" }],
    max_tokens: 32,
  }),
});
if (!response.ok) throw new Error(`NexusAI returned HTTP ${response.status}`);
console.log((await response.json()).choices[0].message.content);
```

## TypeScript

```ts
type ChatResponse = {
  choices: { message: { content: string | null } }[];
};

const response = await fetch("http://127.0.0.1:8000/v1/chat/completions", {
  method: "POST",
  headers: {
    Authorization: `Bearer ${process.env.NEXUSAI_APP_KEY}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "local-text-fast",
    messages: [{ role: "user", content: "Hello" }],
    max_tokens: 32,
  }),
});
if (!response.ok) throw new Error(`NexusAI returned HTTP ${response.status}`);
const result = (await response.json()) as ChatResponse;
console.log(result.choices[0]?.message.content);
```

## TypeScript with the official OpenAI SDK

```ts
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "http://127.0.0.1:8000/v1",
  apiKey: process.env.NEXUSAI_APP_KEY,
});
const response = await client.chat.completions.create({
  model: "local-text-fast",
  messages: [{ role: "user", content: "Hello" }],
  max_tokens: 32,
});
console.log(response.choices[0]?.message.content);
```

## Streaming

The OpenAI SDK supports `stream=True` in Python and `stream: true` in TypeScript;
consume each choice's delta content and close/cancel the stream when the user stops
generation. Streaming disconnect propagates cancellation to the local provider
where the HTTP transport supports it. This behavior is covered by mocked contract
tests; it has not been verified against a live model in this development session.

## Contract and current verification

Implemented routes are `GET /v1/models` and `POST /v1/chat/completions`. Both official
SDKs have passed the repository's mock-provider contract checks. During the current
session, the live Ollama registry was read successfully and returned two installed
models, but no inference request was sent. A live application integration therefore
still requires an exclusive GPU test window and a real inference key created for
that application.

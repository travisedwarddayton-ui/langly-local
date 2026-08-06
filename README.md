# langly-local

The recovered Langly client, containerised, with its ChatGPT endpoint replaced
by the local Qwen on this box.

Two containers, one boundary: **nothing in this project can reach the vendor's
servers.** The client is served locally, every call it makes terminates in our
gateway, and the credentials that shipped inside their APK are not used, stored
or referenced anywhere here.

| Service | Port | What it is |
|---|---|---|
| `gateway` | 8156 | FastAPI. The API for calling the local model, plus the client's chat contract. |
| `web` | 8155 | nginx serving the recovered client bundle. |

Upstream: vLLM `qwen3-30b` on the host's 4090 at `172.17.0.1:8000`. That is the
only upstream this stack has.

## Run it

```bash
cd /mnt/projects/dev/langly-local
sudo docker compose up -d
curl -s localhost:8156/health | jq
```

## The API

### `POST /v1/tutor` — the one to use

One tutor turn through the graph. Measures the learner, corrects, gates the
answer, retries once if the gate fails.

```bash
curl -s localhost:8156/v1/tutor -H 'Content-Type: application/json' -d '{
  "message": "I have went to the shop yesterday and buyed three apple.",
  "name": "Travis",
  "trace": true
}' | jq
```

```json
{
  "reply": "I went to the shop yesterday and bought three apples. ...",
  "assessment": { "level": "A2", "has_error": true, "kind": "grammar", ... },
  "verdict":    { "ok": true, "checks": { "carries_correction": true, ... } },
  "refinements": 0
}
```

| Field | Meaning |
|---|---|
| `message` | The learner's turn. Required. |
| `history` | Prior turns as `[{role, content}]`. Optional. |
| `name` | Learner's name, used in the reply. Optional. |
| `level` | A declared CEFR level, used only as a fallback if assessment fails. |
| `trace` | Return the graph path and every node's output. |

### `POST /v1/chat/completions` — raw model

Plain OpenAI-compatible passthrough when you want the model with no tutoring
layer. The requested model name is ignored; the locally served one is always
used, so existing OpenAI client code works unchanged.

### `POST /v2/proxy/chatai/completions` — their endpoint, our model

The exact contract `com.langly.edmd` posts to. The client sends its own
hard-coded system prompt; we discard it, route the learner's turn through the
graph, and answer in the shape the client's `transformResponse` expects, plus an
`x_langly_local` block reporting the assessed level and whether the gate passed.

### Ops

`GET /health` reports the upstream model. `GET /docs` is the live OpenAPI page.
`GET /v1/public-key` returns the local RS256 public key.

## Why the tutor is a graph and not one call

The teardown of `com.langly.edmd` 2.0.2 found the vendor's entire AI capability
is **one completion behind one hard-coded prompt** that declares every learner
A1, passes no lesson context, and caps the reply at 100 tokens. Nothing measures
the learner, nothing checks the answer, nothing adapts.

Reproducing that shape here would reproduce the weakness. So:

```
assess ─→ generate ─→ evaluate ─→ finalise
                          │  ▲
                          ▼  │
                        refine
```

- **assess** measures the learner's working CEFR level from their own writing
  and finds any concrete error. Level is observed, never declared.
- **generate** writes against that assessment.
- **evaluate** is a gate: does the reply carry the correction that was actually
  needed, answer the question, sit at the learner's level, stay in English.
- **refine** gets one bounded retry carrying the gate's reasons.

Observable difference, same stack, two requests:

| Learner turn | Vendor | Here |
|---|---|---|
| "I have went to the shop and buyed three apple." | A1 (hard-coded) | **A2**, correction issued |
| "Could you clarify whether the subjunctive is still obligatory after verbs of volition...?" | A1 (hard-coded) | **C1**, no correction invented |

Every stage fails closed. No assessment means no claim about level rather than a
guess; an unverifiable gate ships the draft and records that it was unverified.

## What works and what does not

**Works.** The tutor API, the raw passthrough, the client's chat contract, the
locally rendered client config, local token issuance.

**Does not, by choice.** The curriculum, class rosters, progress and billing all
live on the vendor's servers. This project does not call them. Those routes
answer `501 not_implemented_locally` rather than being proxied, so the client
boots and its chat window works, while the course content stays empty. Standing
up a local curriculum would mean authoring content, not fetching theirs.

**Not served.** The bundle's source maps are 404ed at nginx. They were the
analysis input; they do not need to be republished on a listening port.

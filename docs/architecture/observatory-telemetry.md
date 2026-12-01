# Observatory live telemetry and the gateway chat bridge

This is the authoritative reference for two Runtime behaviours that the
Sonder ecosystem integration contract v1 (2026-09-26) assigns to this repo:

- Runtime as a live **Observatory producer**: the content-free event
  vocabulary, the stream and discovery routes, correlation with
  Sonder-Inference, and the `GET /v1/sonder/ecosystem` status document.
- The **HTTP chat bridge**: `POST /v1/chat/completions` reaches a non-Ollama
  provider through the `ModelGateway` when a tier is bound to one.

Observatory owns the wire shapes (`protocol/observatory-events.schema.json`,
`protocol/producer-discovery.schema.json` and `docs/TELEMETRY_PROTOCOL.md` in
Sonder-Observatory). The provider itself (`sonder_inference`, its health,
identity and fallback) is described in `docs/architecture/sonder-inference-provider.md`,
which the provider change adds. The security decision is recorded in
[ADR-2026-09-26-observatory-live-telemetry](../adr/ADR-2026-09-26-observatory-live-telemetry.md).

## HTTP chat through the gateway

`server.py`'s chat path builds Ollama-shaped `/api/chat` payloads. Each
escalation rung binds the provider of its *resolved* tier label
(`server._serve_target`), not of the caller's `model` field:

| Resolved rung label | Provider |
|---|---|
| `fast`, `general`, `code`, `reasoning`, `vision` | `bindings.tier_providers[tier]` |
| `sonder` (the local alias: strict mode, or no chat tier model) | always `ollama` |
| `model:*` pins and hosted/cloud tiers | always `ollama` |

The default route (`model` `sonder`, `local`, blank or `gpt-*`) resolves to
the chat policy tier (normally `general`), so it follows that tier's binding.
A2A's `ChatService` resolves `sonder` the same way, and serves a resolved
`sonder` label through `ProviderDispatchGateway.generate_strict_alias`, which
requires Ollama. HTTP therefore keeps the resolved `sonder` alias on Ollama
too, so both surfaces serve one alias from one provider. Contract section 4
maps the tier `sonder` to `default_generation_provider`; after resolution the
only rung still labelled `sonder` is the Ollama alias itself, so this is
recorded under open questions rather than changing A2A.

When that provider is not `ollama`, the local branch of `_chat_request` hands
the payload to `application/chat/provider_bridge.py`, which converts it to a
`ModelRequest` (system, history and user messages; `temperature`,
`num_predict` and `num_ctx` only; the Ollama model name is dropped) and calls
`model_gateway.generate`. The reply is shaped back into the Ollama form, so
usage counts, receipts and capture are unchanged. The receipt's `model` is
the provider's `ModelResponse.model`.

- The rung binding lives in a ContextVar in `provider_bridge.py`, not in
  `server.py`, so a live reload cannot orphan it.
- The binding is cleared around `model_gateway.generate`, around gateway
  offloads (`_gateway_generate_text`) and around legacy helper calls
  (`_generate_text`). The Ollama gateway re-enters `_chat_request` and takes
  the ordinary Ollama path; it is never intercepted twice.
- The context is the ambient HTTP `OperationContext` (correlation id R, see
  below) with the call's own timeout as its deadline and the host cloud
  policy as its consent. Without an ambient context a local-owner context
  with a fresh correlation id is used.
- Drain: the context's cancellation is the legacy call's `cancel_check`
  only, never the lifecycle coordinator's token. `drain()` cancels that
  token the moment it starts, but an admitted turn is allowed to finish (the
  drain waits for it, up to its deadline), exactly as on the Ollama path. A
  bridged turn in flight when a drain starts therefore returns its answer
  instead of discarding a reply the provider already produced.
- Errors: `DependencyUnavailable` ends the turn with HTTP 503 and the
  provider's message; it is never an escalation reason. Decoder schemas
  (`response_format`), `think=True`, reasoning continuation, native tool calls
  and images are refused with HTTP 400. Other domain errors map as follows:
  `Forbidden` 403, `InvalidInput` 400, `CapacityExceeded` 429,
  `DeadlineExceeded` 504, anything else 502.
- Ollama-only side calls are skipped on a bridged rung: the `/api/show`
  context probe, the request-cache model revision (so the request cache is
  not used), model prewarm and the thinking-model probes.
- The shaped reply carries no `done_reason`: the gateway does not report
  why the provider stopped, and claiming `stop` would hide a truncation from
  code that looks for `length`.
- Memory recall still ranks with the Ollama embedder. When a bridged turn
  gets no query vector it logs a WARNING and names the step in the receipt:
  `sonder_receipt.degraded = ["memory_recall_embeddings"]`.
- With every tier on Ollama nothing above runs.

REPL, MCP tools, interactive agents, workbench, autopilot and fleet paths
resolve the provider from the selected tier. The same applies to ensembles,
web research and audit/helper calls. `/v1/models` and the escalation ladder
may de-duplicate rungs by their Ollama model name, which means nothing for a
tier served by another provider.

These explicit boundaries remain Ollama-specific:

| Explicit Ollama boundary | Behaviour with a non-Ollama binding |
|---|---|
| Exact model pins, strict `sonder` aliases and durable fanout | Remain explicitly Ollama-bound. |
| Images and decoder/schema requests | Refused for a non-Ollama binding, as in the chat path. |
| Sealed single-send codegen canary | Refuses a bound non-Ollama provider. |

When a provider-bound call returns the legacy `ERROR ...` answer (HTTP 200),
or every provider send of the turn failed, the terminal event is
`request.failed`, not `request.completed` (see the vocabulary below).

## Live producer

Composition (`bootstrap/app.py`):

```
RuntimeTelemetry (vocabulary, per-turn state, dispatch_provider observer)
  -> RedactingTelemetrySink (application/capabilities/observability.py)
    -> ObservatoryProducer (adapters/observability/observatory_producer.py)
         bounded ring -> GET /v1/observability/events (SSE / NDJSON)
EventSink -> LocalObservabilitySink -> TeeEventSink(OperationsEventSink,
                                                  EventSinkTelemetryBridge)
```

- Instance id `rt-<12 hex>` per composed graph; session id `rts-<same hex>`.
  A served process composes one graph (the owned default application refuses
  a different configuration), so in practice this is one instance per
  process, as contract section 6.1 says. A process that composes a second
  graph (tests, tools) gets a second instance and a second `session.started`:
  each ring numbers from 0, and sharing one instance id between two rings
  would give two events the same `event_id`. Consumers treat a new instance
  like a restart (contract section 14).
- `event_id` is `<instance_id>-<sequence>`; sequences are contiguous from 0.
  `mono_ns` is the host-monotonic clock shared with Sonder-Inference on the
  same host: `time.monotonic_ns()` (`CLOCK_MONOTONIC`) on Linux and
  `time.perf_counter_ns()` (QueryPerformanceCounter, what MSVC
  `steady_clock` reads) on Windows, where CPython before 3.13 backs
  `time.monotonic_ns()` with the coarser, offset `GetTickCount64`. It is
  read under the same lock that assigns
  `sequence`, so ordering by `(mono_ns, sequence)` (Observatory's replay
  order) agrees with ordering by `sequence`.
  `wall_time` is RFC 3339 UTC with milliseconds and `Z`. `node_id` is the
  hostname. `producer.role` is `runtime` and `producer.synthetic` is `false`.
- Emission does no I/O and never raises. The ring lock covers numbering, one
  clock read and one append of an otherwise serialized line.
- A subscriber that falls behind loses its oldest undelivered events. SSE
  announces the loss with a `: dropped <n>` comment; the count is kept as
  `subscriber_dropped_events` in the producer stats. It is not a producer
  drop.
- `telemetry.dropped` reports only events the producer could not sequence (an
  envelope that failed to serialize), with a cumulative `dropped_events`.
- Streams do not take request admission slots. Drain closes them: the
  coordinator flush hook runs the graph's telemetry close, which emits
  `session.ended` (and a final `telemetry.dropped` when the producer ever
  dropped) and then closes every subscription. A closed subscription still
  receives the events sequenced before the close, so connected subscribers
  see `session.ended`. A drain does not cut streams at its start: admitted
  turns finish first, so subscribers see them end. If the flush hooks never
  run, an idle stream ends 35 s after the drain began.
- A client that disconnects from an idle stream is noticed within about one
  second (the socket is polled for EOF without writing), so its subscriber
  slot is released without waiting for a heartbeat write to fail.

### Routes

| Route | Purpose |
|---|---|
| `GET /.well-known/sonder-telemetry` | Discovery document `sonder.telemetry.producer/1`. Streams `/v1/observability/events` (sse) and `/v1/observability/events?format=ndjson`; links `ecosystem` and `trace`; `vocabularies: {"sonder.runtime.events": 1}`; `stats` with the ring counters. |
| `GET /v1/observability/events` | SSE by default. Format: `?format=ndjson\|sse`, else `Accept: application/x-ndjson`. First write `retry: 2000`; each event `id:` + one-line `data:`; `: keepalive` every 15 s when idle (NDJSON: a blank line). |
| `GET /v1/sonder/ecosystem` | `sonder.runtime.ecosystem/1` (below). |

Resume: `Last-Event-ID` wins over `?last_event_id=`. The same instance with a
retained next sequence replays from there; an older id sends
`: resume-gap <from>-<to>` and the whole window; another instance or no id
replays the whole window; `?since=now` is live only. At most
`SONDER_OBSERVATORY_MAX_SUBSCRIBERS` (default 8) streams run at once; the next
one gets 429 with `Retry-After`.

### Authorization and browser origins

All three routes require administrator authorization exactly as
`/v1/observability/trace` does. In local-open loopback mode that is every
loopback caller; with an API key it is `Authorization: Bearer <key>`.
Discovery reports `auth.required: false` only in local-open mode.

`SONDER_AUTH_MODE=both` is not supported for live telemetry. That mode needs
the API key in `Authorization` *and* an administrator account token in
`X-Sonder-Account-Token`, while Observatory sends a single bearer and the
telemetry CORS grant does not allow the account header. Every telemetry
route, discovery included, therefore answers 401 in `both` mode. This is
deliberate and fails closed: accepting either credential alone would weaken
the two-credential rule `both` exists to enforce. Run the runtime in
`api-key` mode (or local-open on loopback) when Observatory must connect.

DNS-rebinding defence has two layers. The listener's own `Host` policy runs
first, before any routing, and refuses a name it does not trust with 421
`HOST_NOT_ALLOWED` (see SECURITY.md). On a loopback bind the three telemetry
routes then also refuse a `Host` header that does not name `127.0.0.1`,
`localhost` or `[::1]` (any port) with 403 `{"error": {"code":
"forbidden_host"}}`, as Sonder-Inference does (contract section 2.3), even
for a name listed in `[server].allowed_hosts`. A rebinding page is
same-origin, sends no `Origin`, and would otherwise pass the CORS check. The
route check is off when `SONDER_TLS_TERMINATED_BY_PROXY` declares a proxy that
forwards its public name (the listener policy still applies, so that name
must be trusted there), and a request without `Host` (no browser sends one)
is not refused. Other Runtime routes keep the listener policy only.

A request whose `Origin` is present but not allowed gets 403 with
`{"error": {"message": "origin is not allowed", "type": "cors", "code":
"forbidden_origin"}}` on every route (the `code` is additive).

Browser access is controlled by two exact-match allowlists:

- `SONDER_OBSERVATORY_ORIGINS` (`[observability].live_export_origins`) is
  route-scoped: it grants `GET` and `OPTIONS` on the three telemetry routes
  and nothing else. Use this one for Observatory.
- `SONDER_CORS_ORIGINS` is global and also grants every admin route in
  local-open mode. Its preflight answer now includes `Accept`,
  `Cache-Control` and `Last-Event-ID` so streams work for origins already on
  it; do not add an Observatory origin to it just for telemetry.

Entries are exact origins (`scheme://host[:port]`). A trailing `/`, an
upper-case scheme or host and a default port (`:80` for http, `:443` for
https) are rewritten to the browser's spelling with a WARNING instead of
refusing startup; a path, a query or `*` is still a configuration error.

Operator values for Observatory:

| Observatory | Origin to add to `SONDER_OBSERVATORY_ORIGINS` |
|---|---|
| Dev server (`npm run dev`) | `http://127.0.0.1:5173` and `http://localhost:5173` |
| Preview (`npm run preview`) | `http://127.0.0.1:4173` and `http://localhost:4173` |
| Desktop (Tauri) | `tauri://localhost` and `http://tauri.localhost` |

Then connect Observatory to `http://127.0.0.1:11435` (or open
`/?fixture=0&connect=http://127.0.0.1:11435`). The serve banner prints the
discovery URL.

Remote telemetry needs https (a TLS-terminating proxy) and the admin bearer
key. A read-only, short-lived telemetry capability is not specified; until it
is, a remote Observatory needs the admin key and the desktop shell only works
without a token in local-open mode.

## Event vocabulary v1

`sonder.runtime.events` major 1. Every event is content-free:
`text_capture` is `none` and `sampling.level` is `metrics`. Prompts,
responses, summaries, headers, URLs and provider payloads are never exported.
Model labels are at most 96 identifier characters; free text in a model field
is replaced with `[unsafe-label]`.

| Event | Attributes | When |
|---|---|---|
| `session.started` | `role: "runtime"`, `version`, `text_capture: "none"`, `provider_bindings {default_generation_provider, tier_providers, embedding_provider, fallbacks}` | graph composition |
| `session.ended` | `emitted_events`, `dropped_events`, `emit_failures` | best effort when the graph closes |
| `request.started` | `surface: "http.chat_completions" \| "a2a"`, `kind: "chat"`, `stream`, `requested_model`, `workload` | turn start, after request validation |
| `route.selected` | `provider: "ollama" \| "openai_compatible" \| "sonder_inference"`, `operation: "chat" \| "generate"`, `model` (the provider-reported model when the reply names one), `attempt` (1-based in the turn), `status: "ok" \| "error"`, `error_code?`, `upstream_request_id?` (Sonder-Inference's own `sonder.request_id`, kept only when it matches the correlation-id grammar `[A-Za-z0-9._:-]{1,128}`; joins this attempt to SI's logs) | once per provider send inside a turn, from the `dispatch_provider` observer, when the send completes (it carries the reply's model and usage, so a hung send shows no route until it ends) |
| `route.changed` | `from_provider`, `to_provider`, `reason_code`, `attempt`; for a long-context overflow also `from_model`, `to_model`, `estimated_tokens`, `threshold` and `to_worker_id?` (the pool's opaque worker id; the receipt notice names the worker by `host:port`) | attempt k's provider differs from attempt k-1's, a fallback wrapper reports a pre-send fallback, or the long-context overflow moves the first attempt to its model (`reason_code: "context_over_threshold"`) |
| `request.completed` \| `request.failed` \| `request.cancelled` | `outcome`, `total_ms`, `http_status`, `provider`, `model`, `attempts`, `prompt_tokens?`, `completion_tokens?`, `error_code?` | exactly once per started turn |
| `request.failed` (`rejected: true`) | `outcome: "failed"`, `rejected: true`, `surface`, `kind: "chat"`, `http_status`, `error_code` (the HTTP metric label, e.g. `invalid_model`), `requested_model?`, `attempts: 0`, `total_ms` | a chat request from an authenticated caller refused before `request.started` (unknown model, invalid body, multimodal content, forbidden command, rate limit, drain); no `request.started` precedes it, so it never opens a request span |
| `retry.scheduled` | `scope: "provider" \| "model_call" \| "tool"`, `attempt` (the upcoming attempt within the retrying loop; 2 is the first retry), `provider?`, `reason_code`, `tool?`, `delay_ms?` (the back-off waited before the re-send) | emitted by the loop that owns the retry at the moment the re-send is issued, after its back-off and every budget, cancel or admission check: a transient provider retry, a busy-timeout retry, or a failover of the same request to another pool worker or Sonder Inference endpoint (`scope: "provider"`), the tool loop re-asking after a transient model error (`model_call`), or a read-only tool re-executed (`tool`). A retry cancelled during its back-off is not reported, and neither is a pool try refused before its send (admission refusal, an expired budget). Each layer reports its own re-sends, one event per re-send. Compaction, tool-schema, think-option and thinking fallbacks change the request and are not retries. A provider switch is `route.changed`, not a retry |
| `guard.no_progress` | `tool` (an admitted tool name, else `unknown`), `repeats`, `args_hash` (32-hex keyed digest, per process) | once, when one tool call with identical arguments is made the third time in a turn |
| `context.compaction.started` \| `.completed` \| `.failed` | `compaction_id`, `reason_code: "context_overflow"`, `chars_saved` (completed only; characters, not tokens) | the tool loop compacts earlier tool observations after a context-overflow model error |
| `agent.spawned` | `delegation_id`, `parent`, `role` (a closed `AgentRole` value), `task_hash` (32-hex keyed digest of role plus delegated work, per process); envelope `agent_id` = child id | a delegated child is accepted (bridged from `agent.delegation.accepted`) |
| `agent.completed` \| `agent.failed` \| `agent.cancelled` | `terminal_status` (`succeeded`, `failed`, `timed_out`, `cancelled`), `steps`, `delegation_id`, `error_code?` (failed only); envelope `agent_id` = child id | the parent integrates the child's terminal result (bridged from `agent.delegation.terminal`; `timed_out` is `agent.failed`) |
| `telemetry.dropped` | `dropped_events` (cumulative), `emitted_events`, `queue_capacity`, `final` | producer drops |

A pre-send fallback (`SONDER_INFERENCE_FALLBACK=ollama` after a refusal from
cached health) never reaches `dispatch_provider`; bootstrap wires the fallback
wrapper's observer to `provider_attempts.report_provider_fallback`, which
emits `route.changed` (`reason_code: "primary_unreachable"`) before the
fallback's own `route.selected`.

Provider ids come from the `dispatch_provider` labels, which stay unchanged
as capture evidence: `ollama` to `ollama`, `openai-compatible` to
`openai_compatible`, `sonder-inference` to `sonder_inference`.

Error codes are domain codes, never Python class names:

- `route.selected.error_code`: a domain error keeps its code; a timeout is
  `DEADLINE_EXCEEDED`; a refused or reset connection or a provider 5xx is
  `DEPENDENCY_UNAVAILABLE`; a 429 is `CAPACITY_EXCEEDED`; another 4xx is
  `INVALID_INPUT`; an interrupt is `CANCELLED`; anything else is
  `INTERNAL_FAILURE`.
- Terminal events: a model-call failure reports its kind as a domain code
  (`provider_unavailable` -> `DEPENDENCY_UNAVAILABLE`, `timeout` ->
  `DEADLINE_EXCEEDED`, `configuration` and `unsupported_feature` ->
  `INVALID_INPUT`); the kind `cancelled` (for example a client that went
  away) ends the turn as `request.cancelled` with `CANCELLED`. A 200 turn
  whose every provider send failed is `request.failed` with the last send's
  code; a 200 whose body is the legacy `ERROR: ...`/`ERROR contacting ...`
  answer with no failed send is `request.failed` with `ERROR_REPLY`. A
  `configuration` refusal answered with 503 (web research on a bound tier)
  reports `DEPENDENCY_UNAVAILABLE`, not `INVALID_INPUT`. Other
  non-model failures (origin, admission, capture, stream write) report the
  HTTP metric label.

Provider sends outside a turn (background distillation, REPL, MCP) are not
exported in v1. A chat request refused before `request.started` is exported
as one `request.failed` with `rejected: true` (see the vocabulary) only after
the caller authenticated: origin, framing, authentication and
authentication-rate-limit refusals stay off the stream, so anonymous traffic
cannot fill the bounded ring. The event carries the bounded model label and
the metric label, never the body, the error message or the credentials.

Bridged EventSink events: only `model.escalation.decided`,
`model.escalation.outcome` and `agent.delegation.accepted` cross into the
stream as themselves; `agent.delegation.accepted` and
`agent.delegation.terminal` additionally become the `agent.*` events above,
built from validated identifiers, a closed status map and a keyed digest
(never copied through). Runtime `subagent.*` session events remain internal. `summary` is dropped; `detail` is cleaned with the
`LocalObservabilitySink` field rules (`sanitize_event_detail`);
`correlation_id` becomes `request_id` and `operation_id` becomes `run_id`.
Authentication failures and permission receipts never leave the host.

## Turn correlation

The turn id R is:

- `POST /v1/chat/completions`: the HTTP correlation id, returned as
  `X-Sonder-Correlation-Id`.
- `POST /a2a` `SendMessage`: the `messageId` when it matches
  `[A-Za-z0-9._:-]{1,128}`, else the HTTP correlation id
  (`runtime_telemetry.turn_id`). The same R is the provider-facing
  `context.correlation_id`.

`serve.py` binds the request's `OperationContext` as the ambient context for
the turn (`application/context.py`: `bind_operation_context`,
`current_operation_context`). Runtime turn events carry `request_id = R` and
`run_id = R`; `session_id` is the chat session id when one was supplied, else
the process `rts-` id. Gateway offloads during the turn reuse R as their
correlation id. The `sonder_inference` provider sends R as
`X-Sonder-Parent-Request-Id` and `X-Sonder-Run-Id`, so Sonder-Inference events
for the request carry `run_id = R` and `attributes.parent_request_id = R`.

## Ecosystem status

`GET /v1/sonder/ecosystem` (administrator) returns:

```json
{"schema": "sonder.runtime.ecosystem/1", "generated_at": "...",
 "runtime": {"version", "instance_id", "node_id", "base_url"},
 "providers": {"default_generation_provider", "tier_providers": {"fast", "general", "code", "reasoning", "vision"},
               "embedding_provider", "fallbacks": {}, "status": {"<provider>": {...}}},
 "observatory": {"export_enabled", "runtime_stream": {"discovery_url", "sse_url", "ndjson_url"} | null,
                 "stats": {"subscribers", "emitted_events", "dropped_events", "retained_events", "buffer_capacity", "emit_failures"},
                 "cors_origins": [], "connect_urls": [], "warnings": []}}
```

- `providers.status` comes from the model gateway's `provider_status()`; a
  gateway or provider without it reports `{"provider": id, "state": "unknown"}`.
  Sonder Inference's entry includes `tier_models` (`{tier: model}`), the
  model each tier bound to it is served with (additive). It also carries
  `node_health` (per-endpoint health-gate verdicts) and `prefix_locality`
  (cache-locality summary and last routing decision), both content-free;
  `node_health` keys, each verdict's `endpoint`, and
  `prefix_locality.last_decision.selected_endpoint` / `degraded_skipped` are
  display URLs (loopback URL, or scheme and host only for a remote endpoint);
  raw remote paths never appear. Both fields are `null` when the provider's
  settings or health read fails (the entry then carries only `detail`).
- A metered OpenAI-compatible provider (remote endpoint with a spend ledger)
  reports `daily_cap_usd`, `spent_today_usd`, `day_utc`, `calls_today`,
  `key_slot_calls_today` and `cap_reached`, the same keys as the Anthropic
  provider. Loopback or unmetered gateways omit them; a ledger fault leaves
  them out and never fails the status. Reading the ledger takes a
  cross-process file lock (5 s timeout), so a contended lock can delay the
  status response by up to about 5-10 s in the worst case.
- `observatory.stats.emit_failures` counts telemetry-sink exceptions that
  `RuntimeTelemetry` swallowed. It is not `dropped_events` (producer buffer
  overflow); the two are separate and must not be summed.
- `doctor --json` adds an `inference_node` payload (the structured
  `/v1/sonder/node` GPU pool report plus verdict) when a tier is bound to
  Sonder Inference and the inference probes are not skipped.
- URLs use the loopback listener address (`127.0.0.1` for a `0.0.0.0` bind).
- `connect_urls` lists the Runtime base URL (when export is on) and the base
  URL of every provider whose status names telemetry URLs.
- `cors_origins` lists every origin that may read the telemetry routes.
- Warnings cover `embedding_provider = sonder_inference`, a missing
  `SONDER_OBSERVATORY_ORIGINS` entry (a global `SONDER_CORS_ORIGINS` entry,
  such as the Flutter web app, does not count; the warning names those
  origins), disabled export, and synthetic providers. Generation bindings are
  also reported in provider status for tier-bound agent, autopilot, fleet and
  helper calls.
- 404 when export is disabled and the gateway has no `provider_status`
  (contract section 9). With export disabled but a status surface, the
  document is still served with `export_enabled: false` and
  `runtime_stream: null`.

## Configuration

| Variable | `[observability]` key | Default |
|---|---|---|
| `SONDER_OBSERVATORY_EXPORT` | `live_export` | `1`; `0` makes discovery and the event stream 404, and the ecosystem route 404 unless the gateway reports `provider_status()` |
| `SONDER_OBSERVATORY_BUFFER` | `live_export_buffer` | `4096`, clamped to 256..65536 |
| `SONDER_OBSERVATORY_MAX_SUBSCRIBERS` | `live_export_max_subscribers` | `8` (1..64) |
| `SONDER_OBSERVATORY_ORIGINS` | `live_export_origins` | empty |

## Open questions

These are cross-repo shapes the contract does not pin; they are recorded here
rather than invented.

- `subscriber_dropped_events` is exposed in the discovery `stats` block; the
  Observatory discovery schema pins no field for it (additive keys allowed).
- A read-only telemetry capability for remote or token-bearing Observatory
  connections is unspecified; today the admin key is required.
- Contract section 4 maps the tier `sonder` to `default_generation_provider`.
  Runtime resolves the default route to the chat policy tier first (HTTP and
  A2A alike), and keeps the resolved `sonder` alias on Ollama because
  `generate_strict_alias` serves it only there. The contract text should say
  that the default route follows the resolved chat tier's binding.

## Behavior status

| Behavior | Status | Boundary |
|---|---|---|
| HTTP chat, A2A and tier-bound agent work through a non-Ollama provider | Experimental | Logical tier bindings cover agents, autopilot, fleet, helpers, ensembles and web research. Exact model pins, strict `sonder` aliases and durable fanout remain explicitly Ollama-bound; images/schema keep the chat non-Ollama refusal. |
| Observatory live producer (`/v1/observability/events`, discovery) | Experimental | Admin-gated, content-free, loopback by default; same-host clock merge only. |
| `GET /v1/sonder/ecosystem` | Experimental | Provider rows are `unknown` unless the gateway reports `provider_status()`. |
| Read-only telemetry capability | Unsupported | Remote telemetry needs the admin bearer key. |

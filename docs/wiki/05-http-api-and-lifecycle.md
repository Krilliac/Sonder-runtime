# HTTP API & Lifecycle

The HTTP adapter (`sonder_runtime/interfaces/http/serve.py`) is OpenAI-compatible
for chat, plus a production lifecycle and admission layer
(`sonder_runtime/adapters/web/lifecycle.py`).

## Endpoints

| Method & path | Auth | Purpose |
|---|---|---|
| `GET /live` | none | Liveness — returns only `{"status":"alive"}`. |
| `GET /ready` | key, or loopback peer with trusted `Host` | Readiness — 200 only when serving and required deps healthy. |
| `GET /health` | key, or loopback peer with trusted `Host` | Process/dependency state, build, schemas, draining. |
| `GET /version` | key, or loopback peer with trusted `Host` | Build version + commit. |
| `GET /metrics` (path: `[observability].metrics_path`) | key, or loopback peer with trusted `Host` | Prometheus exposition (or a disabled comment). |
| `POST /v1/chat/completions` | key | OpenAI-compatible chat. |
| `GET /v1/models` | key | Route IDs plus exact chat-capable catalog models. |
| `POST /v1/admin/drain` | admin | Begin graceful drain (idempotent). |
| `GET /v1/tools/inventory` | admin | Redacted host developer-tool inventory; optional `category` and `name` filters. See [Host tool inventory](../host-tool-inventory.md). |
| `POST /v1/tools/inventory/refresh` | admin | Force host tool rediscovery (`{}` or `{"full": true}`); returns the same view. |
| `POST /v1/tools/test-run`, `GET /v1/tools/test-run/<id>` | admin (own runs only) | Structured test run through the typed `test_run` / `test_run_result` tools, graded unattended by the permission modes (`test_run` is execution). `202` with the status while running, `200` with the report. Cancel with `POST /v1/jobs/<id>/cancel`. See [Structured test runs](../structured-test-runs.md#over-http). |
| `POST /v1/tools/output-digest` | admin | Typed `output_digest` of exactly one of an owned test-run `job_id` or a guarded `path`. |
| `GET /v1/admin/updates/status` | admin | Durable update state (System page). |
| `GET /v1/sonder/lineage` | admin | Read-only bounded lineage snapshot of jobs and delegated children; filters `root_id`, `status`, `kind`, `node_id`, `include_root`, `max_depth` (up to 32) and `limit` (up to 1000). `503` when lineage is unavailable. |
| `POST /v1/admin/worker-effects/reconcile` | admin | Bounded verifier reconciliation of unresolved worker effects. Optional body limits `page_limit`, `max_pages`, `max_runs`, `time_budget_seconds`, `verifier_timeout_seconds`. This host's own in-flight intents (current owner epoch) are left running; a crashed predecessor's are verified or stay fenced. One pass at a time: a concurrent call gets `429` with `Retry-After: 1`. |
| `POST /v1/memory/replication/batches` | fixed configured peer only | Disabled unless the typed fact-only receiver is enabled; accepts one bounded authenticated replication batch and returns its durable receipt. It is not an operator send, takeover, or failback endpoint. |
| `GET /v1/sonder/status` | admin/owner | Rich host-wide runtime/stats snapshot, including the configured deployment profile and honest capability availability. Ordinary hosted accounts receive only their account and the model catalog. |
| `GET /v1/work-runs`, `GET /v1/work-runs/<id>` | developer/admin (own runs only) | Routed-work runs started by this principal: status (`running`, `returned`, `unknown`, `refused`, `cancelled`, `budget_exceeded`, `interrupted`, `failed`) and, for one run, its persisted answer. |
| `POST /v1/work-runs/<id>/cancel` | developer/admin (own runs only) | Cancel a routed-work run: its effect fence stops holding, so every further file change, host program, or destructive tool is refused. |
| `GET /v1/approvals` | developer/admin | Calls refused unattended that can be approved once (`pending`: call id, tool, redacted preview, count, `denied`, and for a `run_code` call `detail`: its exact code, redacted and cut to 4,000 characters, with `detail_truncated` and the original `detail_chars`) and open approvals (`approvals`); `?limit=1..200`, `?include_spent=1` adds spent, revoked and expired ones. `detail` is returned only in single-owner modes (local-open, api-key); with accounts it is `null` and `detail_hidden` is `true`, because approvals are not yet bound to the requesting owner. |
| `POST /v1/approvals/<call_id>` | authenticated admin or API key (refused under local-open) | Approve exactly one refused, still-pending call once (body `{}` or `{"ttl_seconds": 60..86400}`, default 900; optional `tool`/`digest` must match). `201` with the approval. See [One-shot approvals over HTTP](#one-shot-approvals-over-http). |
| `POST /v1/approvals/revoke/<nonce>` | admin (API key and local-open count as admin) | Withdraw one open approval (body `{}`). |
| `POST /v1/approvals/deny/<call_id>` | admin (API key and local-open count as admin) | Decline one pending call (body `{}`; optional `tool`/`digest` must match). `200` with the denial. It authorises nothing: it revokes the call's open approval and, for 15 minutes, a refusal of the same call does not clear it, approving it is `409 CALL_DENIED` (also when a deny races an approve), and the ledger will not spend it. Only the console `/approve` command can override a standing denial. A waiting turn sees it through the ledger's read-only `denied_for`; `open_for` is the matching read-only check for an open approval. |
| `GET /v1/sessions` | admin | Durable sessions, newest activity first: `id`, redacted `title` (first user message, one line, at most 80 characters), `turns`, `events`, `created`, `updated`; `?limit=1..100` (default 20) and `?after=<next_cursor>`. Ids are storage ids, the same ones `/v1/sessions/<id>/{events,export,replay}` take. |
| `GET /v1/sessions/<id>/transcript?format=md\|json` | admin | The whole chat from the durable event log (not the live history window): every `user.message` and `model.response` in sequence order, with the requested `tier` (`model.requested`), the answering `model` (`provider.responded`) and `model.failed` `error_code` per turn, redacted like `/export`. Same admin authorization as the other session routes; an id outside `[A-Za-z0-9_.-]{1,128}` is `400 invalid_session_id`, an unknown session `404 session_not_found`. The body is JSON (`sonder.http-session-transcript.v1`) with `markdown` (default) or `messages` (`format=json`), `message_count`, `truncated` and `truncated_reason` (`bytes` at 2 MiB of JSON-escaped text, or `events` after 50000 events scanned). The web app's "Copy link" (`<origin>/app/#/c/<id>`) and "Copy chat code" (`sonder:chat/<id>`) name the id this route takes. |
| `GET /v1/sessions/<id>/export?format=atif` | admin | The same bounded, redacted export as an [ATIF-v1.7](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md) trajectory for Harbor / Terminal-Bench tooling (save it as `trajectory.json`): model calls are agent steps with per-step `metrics` (token usage, provider time) and `llm_call_count`, tool calls link to their observations by `tool_call_id`/`source_call_id`, and a delegated child session linked by a `subagent.*` event is embedded in `subagent_trajectories` (at most 16 children per export, 4 levels deep; beyond that the delegation step stays, unresolved). Every string passes the export redaction again. Without `format` (or with `format=sonder`) the body is the unchanged `sonder.session-export.v1` envelope; any other value is a `400`. An export with no representable step is `409 session_atif_unavailable`. |
| `POST /v1/sonder/register` | bootstrap secret, or admin when additional registration is enabled | Create an account (the first admin sends the `X-Sonder-Bootstrap-Secret` header); `201 {"ok": true, "account": {...}, "message": "Account <u> created (role <r>)."}`. |
| `POST /v1/sonder/login` | none in `account`/`either`; the API key in `Authorization` in `api-key`/`both` (401 without it, `login_throttle_http.py:87-89`); throttled | Log in with `username` and `password`; returns `{"ok": true, "token": ..., "account": {...}}`. Send the token on later calls in `Authorization: Bearer` or `X-Sonder-Account-Token` (logout accepts only the latter). Procedure: [configure-authentication](../runbooks/configure-authentication.md). |
| `POST /v1/sonder/logout` | account token in `X-Sonder-Account-Token` only (a token in `Authorization: Bearer` gets 401), plus the API key in `Authorization` in `api-key`/`both` (`serve.py:6579-6592`) | End the caller's account session. |
| `POST /v1/sonder/admin/account` | admin | Change an account's `role`, `tier`, `dev_flags` or `banned` state for `username`. There is no HTTP account-list route. |
| `POST /v1/sonder/admin/saas` | admin session (an admin's API key gets 403) | Read or write the SaaS settings. Empty body reads; `{"feature":"usage_metering_enabled","enabled":true}`, `{"tier":"free","limit":50000}` or `{"api_key_ttl_seconds":3600}` writes one setting. Always returns `{"ok":true,"features":{...},"tier_limits":{...},"api_key_ttl_seconds":n}`; an unknown feature or an unusable value is `400`. |
| `GET /v1/sonder/feed` | any authorized caller | Owner-scoped live execution feed: the caller's own active and recently completed responses (category/name, state, elapsed, redacted summary, current operation). Never exposes prompts, tool arguments, paths, outputs, reasoning, or another principal's work. |
| `GET /v1/client/schema` | any authorized caller | API-008 client/SDK schema envelope (`{"type":"client_schema","version":1,"schema":{...,"digest"},"streams":[{"stream_id","event_types"}]}`). `schema` is derived from the served typed tool catalog; clients cache it and advertise its `digest` on reconnect. `streams` lists the stream ids this server instance serves; they are outside the digest and change on every restart. |
| `POST /v1/client/reconnect` | any authorized caller | API-007 reconnect plan for a `{"type":"reconnect","version":1,...}` body: a stale or missing `schema_digest` returns `refresh_schema` (a malformed one is a 400), a known stream resumes from its watermark in batches of at most `batch_limit` with `has_more`, and an unknown stream or out-of-range watermark is `rejected`. The only stream is the in-memory `control.<instance>` stream of `control.snapshot` permission-mode events. It gets a new id and restarts at sequence 1 with the process, so a cursor from before a restart is `rejected` as an unknown stream and the client refetches the schema for the new id. A malformed body is a 400. |
| `GET /.well-known/sonder-telemetry` | admin | Observatory discovery document (`sonder.telemetry.producer/1`): producer identity, stream URLs, resume window, auth. |
| `GET /v1/observability/events` | admin | Content-free live telemetry stream: SSE by default, NDJSON with `?format=ndjson` or `Accept: application/x-ndjson`; resumes from `Last-Event-ID`. |
| `GET /v1/observability/trace` | admin | Trace projection of the already-redacted in-memory event sink: `?limit=` (1-256) with optional `correlation_id`, `category` and `severity` filters. |
| `GET /v1/observability/operations-events` | admin | Durable operations event log, newest first, redacted on read: `?limit=` (1-200, default 50) and an opaque `?cursor=` from `next_cursor`; a bad cursor is a 400. |
| `GET /v1/sonder/ecosystem` | admin | `sonder.runtime.ecosystem/1`: provider bindings, per-provider status, Observatory stream URLs and connect URLs. |

With `SONDER_OBSERVATORY_EXPORT=0` discovery and the event stream answer
404; the ecosystem route also answers 404 unless the model gateway reports
`provider_status()`, in which case it still reports providers with
`export_enabled: false`. Browsers reach the three routes through the
route-scoped `SONDER_OBSERVATORY_ORIGINS` allowlist, which grants nothing
else; on a loopback bind they refuse a `Host` that is not `127.0.0.1`,
`localhost` or `[::1]` (403 `forbidden_host`, the DNS-rebinding defence).
Stream subscribers are capped (429 with `Retry-After`), never hold a chat
admission slot, and release their slot within about a second of the client
disconnecting. The event vocabulary,
resume rules and Observatory setup are in
[observatory-telemetry.md](../architecture/observatory-telemetry.md).

When a tier is bound to a provider other than Ollama (`SONDER_MODEL_BACKEND`,
`SONDER_<TIER>_PROVIDER`), the model path of `POST /v1/chat/completions`
serves that tier through the model gateway: Ollama-only features
(`response_format`, thinking, native tools) return 400, a provider outage
returns 503 without escalating, a drain that starts mid-turn lets the turn
finish, and `sonder_receipt.degraded` names any Ollama-only step the turn ran
without. The default model (`sonder`) follows the chat policy tier's binding;
exact model pins and the strict `sonder` alias stay on Ollama. Dispatchers
that run before the model path keep their own route: web research (with
`SONDER_WEB_TOOLS`) needs Ollama's tool calls and returns 503 naming the
binding when its tier (`code` by default) is bound elsewhere; natural-language
work intents, ensemble and fanout (developer only) stay on Ollama. A rejected
`Origin` gets 403 with `"code": "forbidden_origin"`.

`/live` may be unauthenticated so an external check never needs the key;
everything else requires credentials when any are configured, with two
exceptions on the account routes. `POST /v1/sonder/login` needs no
credential in `account` and `either` mode (it answers the API-key check only
in `api-key` and `both` mode: `adapters/web/login_throttle_http.py:87-89`),
because it is how an account obtains its token. `POST /v1/sonder/register` is
reachable without credentials only for the very first account, which becomes
admin and must present the one-time bootstrap secret in
`X-Sonder-Bootstrap-Secret` (`admin_auth.py:210-226`); every later
registration is refused unless registration is enabled and the caller is an
authenticated admin (`admin_auth.py:227-233`). Both routes are throttled. The `/ready`,
`/health`, `/version` and metrics routes (the metrics path is
`[observability].metrics_path`, default `/metrics`) skip the key only for a
loopback peer that also sent a trusted `Host`; every other peer needs
credentials. With no key and no account requirement (`local-open`) nothing is
authenticated and every caller is admin and developer, so such a listener must
never sit behind a proxy ([secure-remote-access](../runbooks/secure-remote-access.md)).
A reverse proxy on the same host makes every remote caller a loopback peer, so
it must forward only `/live` and `/v1/*`.

## Host names and `421 HOST_NOT_ALLOWED`

This is the one home for the `Host` rules. Before any routing, the `Host`
header is checked. DNS rebinding needs a hostname the attacker controls and a
listener that answers without credentials, so:

- any IP literal is accepted on any port (`10.0.2.2` from the Android
  emulator, LAN and Tailscale addresses, `127.0.0.1:<forwarded port>`), except
  the unspecified `0.0.0.0` / `[::]`;
- `localhost`, `*.localhost` and this machine's own names are accepted on any
  port. The machine names are the host name, its FQDN and `<hostname>.local`,
  computed once at startup from `gethostname`/`getfqdn` (the FQDN lookup is
  bounded to one second and dropped if it does not finish);
- `[server].allowed_hosts` / `SONDER_ALLOWED_HOSTS` entries are accepted
  (`name` on any port, `name:port` on that port only; at most 64 entries);
- any other well-formed name is accepted when the listener requires
  credentials (`api-key`, `account`, `both` or `either`), because a rebinding
  page holds none; in the unauthenticated `local-open` mode it is refused.

A refusal is `421` with `error.code = "HOST_NOT_ALLOWED"` and an
`error.remedy` naming `[server].allowed_hosts` / `SONDER_ALLOWED_HOSTS`, and
the connection is closed. The server logs a WARNING with the refused name, at
most once a minute per name. Malformed or repeated `Host` headers are always
refused; a request with no `Host` header (HTTP/1.0 tooling; browsers always
send one) is accepted. A name accepted only because credentials are required
does not earn the loopback-peer conveniences: through it, `/ready`, `/health`,
`/version` and the metrics path need the key even from a local browser, and
the local log page is not served.

Consequences for proxies (2026-11-20): a proxy that forwards the public `Host`
(Caddy's default) works against a credentialed listener with no
`allowed_hosts` entry and gets a `421` against a `local-open` one; do not
"fix" the latter by listing the name, because that would publish an
unauthenticated admin API. A proxy that rewrites `Host` to `127.0.0.1:<port>`
(the nginx reference) is accepted as an IP literal. Code:
`sonder_runtime/interfaces/http/host_policy.py:180-232`.

**CORS.** Browser callers get `Access-Control-Allow-Origin` for origins in
`[server].cors_origins` (TOML, `config.py:158`) or `SONDER_CORS_ORIGINS`
(comma-separated; exact match). A literal `*` is kept by the canonical config
path (`config.py:1562-1568`) but never matches an `Origin`, so it grants
nothing (the direct-entrypoint parser drops it, `serve.py:727-732`). Two other
grants exist: a read-only, GET-only route-scoped grant for the telemetry
routes to origins in `[observability].live_export_origins` or
`SONDER_OBSERVATORY_ORIGINS` (`serve.py:4843-4846`), and a same-origin
allowance for the bundled web app when it is enabled (`serve.py:4952`). Allowed request
headers: `Content-Type`, `Authorization`, `X-Sonder-Account-Token`,
`X-Sonder-Bootstrap-Secret`, `X-Sonder-App-Control`, `X-Sonder-Spanda`,
`Idempotency-Key`, `Accept`, `Cache-Control`, `Last-Event-ID`. Exposed
response headers: `X-Sonder-Elapsed-Ms`, `X-Sonder-Correlation-Id`,
`X-Sonder-Spanda-Rsc`, `X-Sonder-Spanda-Clusters`, `X-Sonder-Spanda-Decision`,
`X-Sonder-Spanda-Uncertain`. A proxy must not strip or reject `Origin`.

**Client address.** `X-Forwarded-For` is consulted only when
`tls_terminated_by_proxy = true` *and* the socket peer is inside
`trusted_proxy_cidrs`; it is then read right to left and the first hop outside
those networks is the client. Otherwise the socket peer is the client, so a
local process cannot rotate the header to escape the authentication-failure
limiter or spend another address's budget.

`GET /v1/models` always includes the `sonder` runtime route and configured
tier IDs. It also includes exact installed/discovered models that declare a
chat capability; embedding- or vision-only entries are omitted. Cloud models
appear only after the operator enables cloud use, so clients must treat the
response as the live allowlist rather than a static catalog. A model named
without a tag selects its `:latest` entry, as Ollama reads an untagged name
(an entry with exactly that name wins); no other tag is inferred, and the
turn is judged and reported under the catalog's own name. This route accepts
only models in the catalog the runtime reads directly: a model installed only
on another Ollama pool member is rejected here as unknown, although the MCP
text lanes (chat by name, `ensemble_answer`, `consult`) resolve it pool-wide.

Each row also carries an additive `sonder` object so a client without
administrator access can label routes: a route is
`{"kind": "route", "provider": "sonder_inference", "served_model": "qwen3:14b"}`
(resolved as a chat turn resolves it: `sonder` follows the chat policy tier,
and the model is that tier's `SONDER_INFERENCE_TIER_MODELS` entry or the
default when the rung is bridged, else the Ollama target), and an exact model
is `{"kind": "model", "provider": "ollama"}` because exact pins always run on
Ollama. Only provider and model ids appear; `provider`/`served_model` are
null when they cannot be resolved. Endpoint URLs and health stay on the
admin-only ecosystem route.

The administrator `/v1/sonder/status` projection includes `deployment` with
the configured members, canonical `profile_id` (`single-pc` or `two-pc`), local
control-state scope, and per-capability `available`/`reason` values. A preferred
primary is advisory. In the currently supported profiles, automatic takeover,
failback, explicit promotion, acknowledged state replication, worker-epoch
fencing, and quorum remain explicitly unavailable until their external
authority prerequisites are integrated.

`deployment.recovery_posture` is a read-only summary shared by the API, app,
and REPL. It reports automatic takeover and failback as unavailable and names
the independent-witness, fencing, replication, and ownership-epoch evidence
required before an automatic owner transition can be considered. It neither
contacts a peer nor changes ownership or fence state.

## Chat request

```json
POST /v1/chat/completions
{ "model": "sonder",
  "messages": [{"role":"user","content":"..."}],
  "session": "optional-session-id",
  "project": "optional-project-scope" }
```

A full chat UI owns conversation state (resends the transcript). A thin
client that names a `session` but sends only the current message gets
server-side history rebuilt from the stored session — so both contracts
work. A client that owns its transcript and must never have server history
injected (for example after it cancelled a thread's first turn) sends
`"history": "client"`; the default is `"auto"`, and any other value is a
`400`. `choices[0].message.content` contains only the answer; bounded
observable execution metadata is returned separately as `sonder_activity`.

The administrator-only `/v1/sonder/status` snapshot also contains
`operational_capabilities` (schema version 1). It is a read-only projection of
already-applied configuration and injected transports: request-level Ollama
pooling, complete-job compute placement, authenticated memory-batch and
content-addressed artifact transfer, plus their bounded limits. When the
memory transport is available, its reason identifies it as fixed-peer,
operator-invoked, project-scoped fact replication: every configured peer must
return a durable receipt before the source cursor advances. That is
all-fixed-peer receipt evidence, not quorum or high availability.

The mobility projection always reports
`automatic_takeover_available: false` and
`automatic_failback_available: false`. It also reports model sharding,
automatic memory/artifact migration, and indefinite-scale providers as
unavailable until those separate ownership and provider systems exist. Reading
the projection never probes a peer, loads a model, enrolls a receiver, changes
runtime state, or invokes `replicate_once()`.

The status snapshot may include a local `memory_replication` service state when
the typed feature is enabled. It contains only the configured peer identities,
bounded cursor, receipt identities/cursors, and stable pending/failure reasons;
it never contains a fact payload, peer origin, checkpoint path, or secret.
There is no public HTTP endpoint that invokes `replicate_once()`. The batch
route above is only the inbound fixed-peer receiver.

The supported chat subset currently includes `model`, `messages`, `stream`,
`session`, `project`, `history`, `context_size`, and the consented location
fields.
`project` scopes durable facts, which the served route namespaces per
principal. When the value names an existing directory inside the
deployment's configured file roots (`SONDER_FILE_ROOTS` and the roots
file), routed natural work (the workbench agent) runs in that directory;
that scopes the agent to a directory the deployment already exposes and
never widens its reach. A bare name stays a memory namespace, and a
directory outside the roots is ignored for routing (measured in
`../architecture/evidence/MODEL-TRIALS-2026-09-03.md`).

Non-streaming responses populate standard OpenAI `usage` from the current
request's observed model counters. For an SSE response, request an additional
terminal usage chunk with:

```json
{ "stream": true, "stream_options": { "include_usage": true } }
```

That final chunk has an empty `choices` array and a `usage` object. It appears
immediately before `[DONE]`; ordinary streams remain unchanged.

For an ordinary model turn with `stream: true`, the response commits to SSE
as soon as generation starts: the `200` headers and an SSE comment
(`: keep-alive`) are sent immediately and repeated every
`[server].stream_heartbeat_seconds` (default 15, `SONDER_STREAM_HEARTBEAT_SECONDS`)
until the answer is ready, so client and proxy idle timeouts no longer expire
during a slow CPU generation. The answer itself still arrives as one content
chunk: the generation pipeline (retrieval, critic and retry passes,
escalation) produces it only when the turn completes, so it is not
token-streamed. `X-Sonder-Elapsed-Ms` on such a stream is the time to the
headers; the final chunk's `sonder_elapsed_ms` is the full duration. Because
the status is already `200`, a model or capture failure after that point is
delivered as one terminal SSE event with `"object": "error"` and an
`error.code` (`MODEL_CALL_<status>`, `SESSION_CAPTURE_UNAVAILABLE`,
`INTERNAL_ERROR`), followed by `[DONE]`. Slash, web, work, structured, and
multi-sample (Spanda) turns keep the previous framing, and non-streaming
responses are unchanged.

`context_size` must be absent, `null`, `""`, or a positive token count
(`8192`, `"32k"`, `"1m"`); anything else is `400 invalid_request` instead of
silently selecting the default window. Surrounding whitespace in `model` is
ignored and not echoed back. On the default `sonder` route, a message that is
only one unknown `/word` is answered with a short "no command with that name"
reply instead of a model call; a sentence that merely starts with `/` still
reaches the model.

## Routed work runs

A chat turn that the host routes to an execution lane (workbench, fleet, or
autopilot) runs as a **work run** with id `wr-…`:

- The request waits at most `[server].work_wait_seconds` (default 240,
  `SONDER_HTTP_WORK_WAIT_SECONDS`). A run that finishes in time answers
  inline; otherwise the reply names the run id and `sonder_receipt.chat_work`
  carries `status: "running"`, `work_run_id`, and the routes as data
  (`get_url`, `cancel_url`); the reply text itself names no HTTP routes. The
  answer is persisted and returned by `GET /v1/work-runs/<id>` (bounded to
  256 KiB, retained 7 days).
- `[server].work_budget_seconds` (default 1800,
  `SONDER_HTTP_WORK_BUDGET_SECONDS`) is a wall-clock budget. After it, or
  after `POST /v1/work-runs/<id>/cancel`, the run's effect fence no longer
  holds: the permission gate refuses every further file change, host program,
  or destructive tool, and the run ends as `budget_exceeded` or `cancelled`.
  A model step already in flight cannot be preempted from the HTTP layer; the
  lane's remaining steps run to their step bound without effects. The fence
  covers effects on the run's own thread (the workbench lane). Fleet workers
  and autopilot runs execute on their own threads under their own fences, so
  cancelling the work run does not stop them; use their cancel surfaces
  (`/master_cancel`, `/autopilot cancel`).
- A shutdown drain also fences every work run: once the runtime is draining,
  further effects are refused and the run ends as `interrupted`. A run that
  outlived its request still counts as an in-flight mutation, so the drain
  waits its bounded deadline for the current effect to finish.
- At most `[server].work_max_running` (default 2,
  `SONDER_HTTP_WORK_MAX_RUNNING`) runs execute at once; another routed turn
  is refused with `429 WORK_CAPACITY_EXHAUSTED` and `Retry-After`. Runs parked
  on an approval free their slot but still count toward
  `[server].work_max_live` (default 0 = max(8, `work_max_running`), `SONDER_HTTP_WORK_MAX_LIVE`); past it the
  same refusal applies.
- A run left `running` by a stopped process is reported `interrupted` after
  restart.

## Agent delegation and background status

`POST /v1/agent-lanes/delegate` accepts `task`, optional `project`,
`parent_session_id`, and `command_id`, plus the existing bounded lane options.
It returns the usual lane receipt with additive `delegation` metadata containing
`lane_id`, `folder`, and an `open` target for the Agents surface. A stable command
ID replays the same request; changing its task or project is rejected. The chat
spelling `/delegate <task>` puts the navigation data in `sonder_receipt.agent_lane`.
Creation folders require host administrator authorization, and all lane execution
retains the existing principal/grant/permission checks.

`GET /v1/background-work?limit=100` is an authenticated read projection with
`groups.lanes`, `groups.fleets`, and `groups.autopilot`, plus truncation flags.
Fleet rows contain bounded child previews and complete child status counts.
The limit counts masters, so a fleet's children cannot hide its master. Legacy
fleets are administrator-visible; autopilot uses the same account owner namespace
as its existing status/cancel commands. Local operator requests include locally
started runs. This projection does not start work or reconcile process leases.

`GET /v1/agent-lanes?order=newest` adds descending creation-order pagination.
The default order and cursor behavior remain unchanged for existing clients.
Cancel remains `POST /v1/agent-lanes/<id>/cancel`, `/agentcancel <id>`
(`master_cancel`), or `/autopilot cancel <id>`; the aggregate has no mutation route.
Orchestration choices are trusted data in `sonder_receipt.orchestration.choices`,
available in both JSON replies and the final SSE receipt.

## One-shot approvals over HTTP

When the permission gate refuses a file change, host program or destructive
tool because nobody is present to answer the mode's ask, and the call carried
arguments, the refusal names the call (`/approve <call id>` in the text) and
notes it as pending in the approval ledger. The chat response then also
carries it as data, in `sonder_receipt.refusal`:

```json
{ "kind": "refused", "tool": "file_write", "call_id": "3f9a12c0d4e5b6a7",
  "risk": "mutation", "mode": "manual", "mode_label": "manual",
  "reason": "file_write changes files and nobody is here to answer ...",
  "remedies": [
    {"kind": "approve_once", "call_id": "3f9a12c0d4e5b6a7", "method": "POST",
     "path": "/v1/approvals/3f9a12c0d4e5b6a7", "console": "/approve 3f9a12c0d4e5b6a7"},
    {"kind": "switch_mode", "modes": ["acceptEdits", "auto"]},
    {"kind": "allow_rule", "console": "/permissions"},
    {"kind": "console", "detail": "run it from the console and answer the prompt"} ] }
```

Under `local-open` (below) neither HTTP grant works for the caller, so the
receipt does not offer them: `approve_once` carries no `method`/`path`, only
`console`, plus `"http_available": false` and `"http_refusal":
"APPROVAL_REQUIRES_AUTHENTICATED_ADMIN"`; a `switch_mode` to a mode that
would raise the current one carries `console` (`/mode <mode>`),
`"http_available": false` and `"http_refusal":
"PERMISSION_MODE_ESCALATION_REFUSED"` (a mode change that is not a raise
keeps the plain form); and a last `{"kind": "authenticate", "detail": ...}`
names the restart (`SONDER_API_KEY`, or `SONDER_REQUIRE_ACCOUNT=1` with an
administrator account token) that restores both.

The text is unchanged. `/write`, `/append` and `/edit` typed in chat name
their call the same way the catalogued `/file_write path=… content=… mode=…`
spelling does, so either spelling is approved by the same id. When a turn
refuses several calls, the last is described and `refusals_in_turn` counts
them.

`POST /v1/approvals/<call_id>` is the attended answer to that ask. The
security decision: an authenticated administrator POST is an attended
approval surface, the same precedent as `POST /v1/permission-mode`. Listing
(`GET /v1/approvals`) needs a developer or administrator, but approving,
denying, or revoking issues or changes authority another caller spends later,
so it needs exactly what chat's `/permission_approve` needs: the administrator
role its system operation is bound to (the deployment API key counts; a
developer account may list but not approve, deny, or revoke). Under
`local-open` (no `SONDER_API_KEY` and no `SONDER_REQUIRE_ACCOUNT=1`, including
`api-key` with no key on a loopback bind) no credential stands behind the
POST, so approving is refused with `403 APPROVAL_REQUIRES_AUTHENTICATED_ADMIN`,
whatever account token is sent; approve at the console with `/approve <call_id>`
instead. Listing, denying, and revoking stay allowed there.
`POST /v1/permission-mode` holds such a caller to lowering the mode the same
way: a raise above both the current mode and `manual` answers
`403 PERMISSION_MODE_ESCALATION_REFUSED`, with `mode` (the mode still in force)
beside the error; run `/mode <mode>` at the console instead. Lowering the mode,
or returning from `plan` to `manual`, stays allowed. The person holding the
credential approves one
exact call:

- only a call that was refused and is still pending can be approved; there is
  no approve-in-advance over HTTP (the console's `/approve call` keeps that);
- the path takes the 16-character call id or the full 64-character digest,
  never a shorter prefix, and a body `digest` or `tool` that differs from the
  pending call is refused with `409 CALL_DIGEST_MISMATCH`. Changing any
  argument makes a new call that needs its own approval;
- a call whose stored preview does not show everything the approval would
  cover (part of it was redacted or cut; the preview starts with
  `[approval covers text not shown: ...]`) is refused with
  `409 PREVIEW_INCOMPLETE`; approve it at the console with
  `/approve call <tool> <arguments json>`, which binds the arguments given;
- a call has at most one open approval: a second POST answers
  `409 APPROVAL_ALREADY_OPEN` with the existing one. An `Idempotency-Key`
  retry replays the first response, with the refusal codes listed below;
- the ledger spends the approval atomically on the next unchanged call from
  any surface and it expires after `ttl_seconds`; the mode is not changed;
- the approver is recorded as `<role>:<username>` (the account's own role,
  for example `admin:ada`), `admin-key` (the deployment API key) or
  `local-open`, with surface `http`, and the action is audited on the
  direct-tool path as `permission_approve`.

Errors: `401` without credentials, `403 FORBIDDEN` for an ordinary account
(and for a developer account that approves, denies, or revokes),
`403 APPROVAL_REQUIRES_AUTHENTICATED_ADMIN` for an approval under `local-open`
(and `403 PERMISSION_MODE_ESCALATION_REFUSED` from `POST /v1/permission-mode`
for a mode raise under `local-open`),
`400 INVALID_CALL_ID` / `INVALID_TTL` / `INVALID_REQUEST`,
`404 CALL_NOT_PENDING` (already approved and run, aged out, or never refused),
`404 APPROVAL_NOT_OPEN` on revoke, and `503 APPROVALS_UNAVAILABLE`.

`response_format` is available only for an isolated direct-model turn:

```json
{ "response_format": { "type": "json_object" } }
```

or a deliberately small strict-schema contract:

```json
{ "response_format": {
  "type": "json_schema",
  "json_schema": {
    "name": "result",
    "strict": true,
    "schema": {
      "type": "object",
      "required": ["ok"],
      "properties": {"ok": {"type": "boolean"}},
      "additionalProperties": false
    }
  }
} }
```

The runtime sends that schema as Ollama's decoder-side `format`, then parses
and fully post-validates the direct model text before returning it. It supports
only typed object/array/scalar nodes plus `enum`, `const`, properties/items,
additional-properties, length/count, uniqueness, and numeric-bound keywords;
references, combinators, patterns, annotations, and untyped nodes are rejected
with `400 invalid_request`. `json_schema` must contain exactly `name`,
`schema`, and `strict: true`.

Structured turns do not use slash commands, natural model selectors, feedback,
web, execution, tool, code-repair, activity-footer, or history-learning paths;
an apparent control route is rejected with `400 invalid_request`. This keeps
the returned assistant content exactly the validated model output. Normal model
selection, cloud opt-in/privacy checks, and `stream: true` SSE framing remain
unchanged; the whole validated JSON document is emitted in the normal final
assistant SSE chunk (not token-streamed).

## Process & dependency state

`sonder_service_state.py` tracks one process state and per-dependency
states, with validated transitions:

```
STARTING → MIGRATING → READY ⇄ DEGRADED → DRAINING → STOPPING
                         └────────────────→ FAILED
```

- **READY** requires valid config, writable state, compatible schemas,
  readable policy, and Ollama reachable when the profile needs inference.
- **DEGRADED** = an optional dependency lost; still serves.
- Losing a **required** dependency (Ollama) makes `/ready` 503 with the
  dependency named, while `/live` stays 200 — no false success. A
  background probe recovers readiness automatically (~15s).

## Admission (per chat request)

1. Correlation ID assigned.
2. Peer / trusted-proxy validation.
3. Auth-failure token-bucket limiter (per peer).
4. Authentication (constant-time key compare; rotation overlap honored).
5. Header/body-size limits.
6. Bounded concurrency slot; queue-depth cap; admission deadline.
7. Parse/validate; resolve privilege.
8. Execute. Model turns are bounded by the provider timeout; routed work runs
   by the wall-clock budget and cancel surface above, which fence effects but
   cannot preempt a model call already in flight.
9. Structured completion + metrics.

Rejections use one standard envelope:

```json
{ "error": { "code": "CAPACITY_EXHAUSTED", "message": "...",
             "correlation_id": "req_...", "retryable": true } }
```

Codes: `CAPACITY_EXHAUSTED` (429, queue full), `ADMISSION_TIMEOUT` (504),
`MAINTENANCE_MODE` / `DRAINING` (503), `AUTH_RATE_LIMITED` (429),
`UNAUTHENTICATED` (401). OpenAI-compatible error shapes are preserved
alongside.

## Request-body framing

Steps 2, 3, and 5 above answer before the request body is read, as does
`POST /v1/admin/drain`. A body left on the socket cannot be allowed to become
the next request on a reused connection, so the adapter either takes a small
framed body off the socket and keeps the connection usable, or answers with
`Connection: close`. Clients therefore see `Connection: close` on an oversized
body (413) and on any request whose framing was rejected — a duplicated or
non-numeric `Content-Length`, or a transfer coding, neither of which is
supported. Nothing beyond the accepted request-size limit is ever read.

An optional `Idempotency-Key` header on a POST makes a served action (slash
work controls, permission-mode changes, approvals, fanout controls, drain) replay-safe
for that principal and action. A key longer than 512 characters, or a repeated
`Idempotency-Key` header, is rejected with `400 invalid_request` before
dispatch rather than running the action without replay protection.

One key names one request. Reusing a key for a *different* request (another
action, mode, fanout model, or session) is refused and nothing runs. On
`/v1/permission-mode`, `/v1/approvals/…` and
`/v1/fanout/<id>/{cancel,resume,synthesize}` a
refusal is never a `200`; it answers with `error.code`:

| Code | Status | Meaning |
|---|---|---|
| `IDEMPOTENCY_KEY_REUSED` | 422 | The key already names a different request. |
| `IDEMPOTENT_ACTION_COMPLETED` | 409 | It completed before this server process; not re-run. |
| `IDEMPOTENT_ACTION_UNCERTAIN` | 409 | An interrupted process left its outcome uncertain; not re-run. |
| `IDEMPOTENCY_CAPACITY_EXHAUSTED` | 429 | Receipt budget full; retry later (`Retry-After`). |
| `IDEMPOTENCY_RECEIPT_UNAVAILABLE` | 503 | Receipt store unavailable; nothing started. |

Chat-routed actions (slash work controls, natural work) keep answering with
the refusal text as the assistant reply.

## Graceful drain

On `SIGTERM`/`SIGINT` or `POST /v1/admin/drain`: state → DRAINING, reject
new mutating work, cancel non-durable foreground requests, let durable
task steps reach a checkpoint, mark unfinished ownership interrupted at
the deadline, flush logs/events, close databases, stop. The drain
deadline is below the service manager's kill timeout. See
[start-stop-drain](../runbooks/start-stop-drain.md).

## Metrics

Bounded Prometheus metrics (no high-cardinality labels): `sonder_build_info`,
`sonder_process_state`, `sonder_requests_total{route,result}`,
`sonder_request_duration_seconds`, `sonder_active_requests`,
`sonder_model_calls_total{tier,result}`, `sonder_auth_failures_total{reason}`,
`sonder_backup_age_seconds`, plus content-free measured-inference histograms
for backend phases and token throughput. Model-call `tier` is only `local` or
`cloud`, and `result` is only `ok` or `error`; exact model names and configured
aliases are never exported. Inference labels are closed sets
(`backend`, `phase`, `direction`, and explicit `cold`/`warm` state); prompts,
responses, model names, and endpoints are never exported. Absent the Prometheus client the
metric calls are cheap no-ops and `/metrics` returns an explanatory comment.

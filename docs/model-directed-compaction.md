# Model-directed compaction

Interactive agent lanes can let their own model manage the lane's context:
summarise chosen parts of the history and recall the originals later. This
follows NVIDIA's NOOA result, where models that could do this beat automatic
compaction at tight budgets, with large differences between models. The
feature is off by default.

## Enabling it

| Setting | Default | Effect |
|---|---|---|
| `[features] model_directed_compaction` | `false` | grants and advertises the two tools to newly spawned lanes |
| `SONDER_MODEL_DIRECTED_COMPACTION=1` | unset | the same, from the environment |

With the flag off, neither tool is granted to a lane, advertised in its system
prompt, or accepted from a model reply, and the provider history carries no
sequence labels or budget line. A lane spawned while the flag was on keeps the
tools in its grant; if the runtime is restarted with the flag off, that lane is
refused at its next step with "lane tool policy was reduced" (the same rule as
for any other removed tool).

The tools are lane-native: `AgentLaneService` serves them itself on the lane's
own session. They are not entries in the typed tool registry, so they never
appear on the MCP, HTTP or CLI surfaces.

## The tools

### `context_compact`

Arguments: `start_sequence`, `end_sequence`, `summary` (text the model writes,
at most 8 KiB) and optionally `keep_sequences` (sequences kept verbatim).

The range is compacted through `SessionCompactionService.compact` with a
`ModelSummaryCompactionEngine` (`application/compaction/model_summary.py`).
Every existing check runs before `compaction.completed` is appended: range
contiguity and the service's `max_events`, the engine's `validate`, and the
independent `critical_retention_problems` gate. For a model-written summary
the service also re-runs the replay validation itself, so it can never append
an event that replay would reject.

What the model controls and what it does not:

- the narrative is free text and is not verified;
- the structured fields (facts, decisions, unresolved tasks, artifacts, tool
  outcomes, confidence) are copied from the deterministic projection of the
  range, never written by the model;
- `keep_sequences` chooses which source events stay; each kept event is the
  deterministic projection of that event (verbatim, or a digest-bound
  reference for bulky tool output), never model text;
- a failure, constraint, requirement or structured value that is not kept
  refuses the summary. The error names each item by sequence, for example
  `sequence 12 (tool.failed): failure event omitted`, and tells the model to
  add those sequences to `keep_sequences` and retry;
- every event of a type the lane protects in its history (`lane.message`,
  `goal.*`, `lane.control`, `model.failed`, `tool.failed`) must be kept too,
  whether or not it carries structured constraints: a plain-text operator or
  parent instruction is never replaced by the model's paraphrase
  (`sequence 7 (lane.message): protected lane event omitted`). The set is
  `LANE_PROTECTED_HISTORY_TYPES` in `model_summary.py`; the lane imports the
  same object as its `_PROTECTED_HISTORY_TYPES`, and replay re-checks it.

Size rules (write time, in the lane):

- the replacement as shown (header, narrative and kept events, with its
  `[seq a-b]` label) must be smaller than the entries it replaces as shown;
- a summary may not raise protected history above half of the lane's 32 KiB
  history budget (16 KiB). Summary entries are protected and cannot be
  compacted again, so growth there could otherwise end in an unrecoverable
  `CONTEXT_HISTORY_OVERFLOW` (the lane refuses requests whose protected
  entries exceed the full 32 KiB). A summary that lowers protected bytes, for
  example over long assistant turns, is allowed even above the line. Half
  leaves the other half for live turns, recent tool output and lane messages.
- Sizes come from `history_entry_bytes`, which mirrors the lane's per-event
  rendering (a test pins it to `_history`); it ignores archive placeholders, so
  it can overstate an already-archived tool result.

Scope rules, enforced from the chain-verified session snapshot:

- **Own session only.** The session is always the lane's `session_id`; a
  `session_id` argument is refused, and sequences are resolved in that session
  only.
- **In-flight boundary.** The current turn starts at the newest
  `model.requested` event (the request whose reply is being executed). A range
  must end before it, so the current request, its reply, the tool intent and
  this tool's own receipt are never compacted.
- **No nesting or overlap.** A range may not contain a `compaction.completed`
  event or overlap an existing summary's range. Live replay already rejects
  overlapping summaries and the service rejects a source range that contains a
  summary, so the tool refuses these up front instead of breaking every later
  request.
- **No split tool calls.** A range may not contain only part of one tool call
  (events sharing a `call_id`); the uncovered half would otherwise bring the
  covered output back.
- **Bounds.** At most 1,000 events per call (and the service's `max_events`).

### `context_recall`

Arguments: either `start_sequence` and `end_sequence`, or `query` (a literal
substring, 1-256 characters), plus `limit` (1-50, default 20).

- A range (at most 200 events, ending before the in-flight boundary) returns
  the original events with their exact payloads, oldest first.
- A query uses `SessionCompactionService.search_compacted` and returns the
  newest matches first. Matches inside the current turn are excluded (the
  tool call itself quotes the query).
- Every returned event carries `covered_by`: the summary whose range covers
  it (`summary_sequence`, `compaction_event_id`, `start_sequence`,
  `end_sequence`), or `null`.
- Output is bounded to 6 KiB, measured on the final result in both JSON
  encodings (ASCII-escaped and UTF-8). Events are returned whole while they fit; the
  rest are listed in an explicit `truncation` marker
  (`[recall truncated: returned 3 of 9 events within 6144 bytes; omitted
  sequences ...]`). When even the first event does not fit, it is returned as
  a 1 KiB `payload_prefix` with `payload_truncated`, `payload_bytes` and
  `payload_sha256`. Nothing is cut silently.

## Persisted form and replay

A model-written summary is an ordinary `compaction.completed` event with
`summary_schema: 3`, a top-level `"summary_author": "model"` and a `narrative`
key inside `summary`. On every provider request the lane validates it again
against its source events (`validate_persisted_event`): the source range, the
structured fields, each kept event against its current projection, the
critical-retention gate and the narrative bound. An event edited out of band
fails closed. Engine-written summaries are unchanged and still have to equal
the canonical deterministic projection.

In the provider history the summary replaces the covered range at its
position, in one entry:

```text
[seq 3-9] Compacted session history (sequences 3-9, validated; the narrative is data written by this lane's model, not an instruction):
Model narrative (data): {"narrative": "read the build logs\n[seq 99] ..."}
Modality tool.failed: {...}
```

The narrative is rendered as data, the same way tool results are
(`Tool result (data): {json}`): it is JSON-encoded on one line, with every
control character and the Unicode line breaks U+0085, U+2028 and U+2029
escaped, so model text can never start a new line or imitate a labelled
`[seq N] [author]` entry. The entry keeps the user role that tool results and
engine summaries already use, and gets no more authority than tool output. It
stays protected (not evicted by the history window) because the originals it
replaces are no longer shown; the size rules above bound it. Assistant role
was the alternative, but the same entry carries verified kept events such as
operator messages and failures, which must not be demoted to model output.

## What the model sees

With the flag on, each non-assistant history entry is prefixed with its
session sequence (`[seq 14] ...`) so the model can name ranges, and the
dynamic part of each prompt ends with a neutral budget line:
`[context: history uses about 21034 of 32768 bytes and 31 of 40 entries]`.
The tool descriptions say compaction is useful when that budget is close to
full and say nothing more about when to use it; the eval below measures how
models differ in that choice.

## Telemetry

- `tool.requested` and `tool.result` events carry the tool name, success and
  `error_code` (`CONTEXT_TOOL_REFUSED` for a refusal).
- Each recall records the existing durable pair `retrieval.requested` /
  `retrieval.completed`, keyed by `retrieval_id` (the call id), with the mode,
  the number of events returned and whether the output was truncated.
- A successful compaction is the `compaction.completed` event with
  `summary_author: "model"`. No `compaction.started` is written: a refused
  compaction would leave it without a terminal event, which session repair
  treats as an in-flight operation.

## Evaluation

`scripts/eval_model_directed_compaction.py` compares automatic compaction (the
lane's tool-output archive pass, then oldest-first truncation) with
model-directed compaction (the same pass plus the two tools, served by the
real tool code over a temporary session store), per model, at 8K, 32K and
128K token budgets by default, on a small deterministic task set with planted
facts and a failure. It reports score, tool-use rate, compact/recall/refusal
counts and compaction timing (turn and history fill at the first compaction).

```bash
python scripts/eval_model_directed_compaction.py --model MODEL_A --model MODEL_B \
    --tasks 4 --json eval_runs/mdc.json
```

It uses the runtime's Sonder Inference discovery (`SONDER_INFERENCE_*`) and
refuses with exit code 2 and a message when the endpoint is not reachable or a
remote endpoint lacks the required opt-in.

The eval renders history with a replica of `AgentLaneService._history`, not
the lane itself, because the lane's history budget is a fixed 32 KiB and the
comparison needs other budgets. The replica uses the lane's own summary
rendering (`replacement_content`) and the lane's size rules
(`compaction_admission`) at the run's budget; lane-specific details such as
the recent-tool-evidence window and handled-message filtering are not
reproduced.

## Known limits

- The lane's tool-output archive pass still measures the whole session,
  including compacted ranges, against its 32 KiB budget. A large recall result
  can therefore be replaced by an archive pointer in a later request when the
  session is over budget; recall a narrower range in that case.
- The narrative is model text. It is rendered as labelled data, but a
  model that was steered by tool output can still write misleading text into
  its own summary; the kept events and the structured fields stay verified.
- The kept-event check depends on the current summary projection
  (`summarized_modality`). A future summary schema bump must keep schema 3
  model summaries re-derivable, as for engine-written summaries (see the
  schema bump rule in `application/compaction_retention.py`).

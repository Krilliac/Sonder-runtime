# Running Orrery as a tier model

Orrery checkpoints follow the Qwen2.5/Qwen3 conventions that Sonder Inference
and the runtime already parse, so a tier can run an Orrery model with no
Orrery-specific code. This page is the operator procedure; the byte-level format
(special tokens, ChatML template, Hermes tool calls, Qwen2.5-Coder FIM) is
Orrery's `RUNTIME-FORMAT.md`.

## What the runtime relies on

| Need | Convention Orrery follows | Where the runtime reads it |
|---|---|---|
| Chat | ChatML with text roles (`<|im_start|>assistant\n`), stop on `<|im_end|>` | `/v1/chat/completions` |
| Tool calls | Hermes `<tool_call>{"name": ..., "arguments": ...}</tool_call>`, parsed by the server into OpenAI `tool_calls` | health `tool_calling` capability (`SONDER_INFERENCE_NATIVE_TOOLS=auto`) |
| Code infill | Qwen2.5-Coder PSM (`<|fim_prefix|>`, `<|fim_suffix|>`, `<|fim_middle|>`) | health `fim` capability, `POST /v1/completions` with `suffix`; needs a sonder-infer build with FIM support (see section 4) |
| Sampling | runtime-chosen defaults (Orrery publishes none) | `orrery-code` / `orrery` rows in `request_tuning.BUILTIN_FAMILIES` |

Architecture target: dense GQA zero-core presets export as HF `Qwen3ForCausalLM`
and GGUF architecture `qwen3` (`logit_softcap` must be 0). Export is done on the
Orrery side; the runtime only needs the resulting `.gguf`.

## 1. Export

Follow Orrery's `RUNTIME-FORMAT.md` to produce `orrery-150m-code.gguf` (and an
Ollama `Modelfile` if you use Ollama). Check that the GGUF carries the chat
template and its stop token (`<|im_end|>` for a chat export, `<eos>` for a `--role base`
FIM-only export); the runtime does not inject either.

## 2. Serve

Sonder Inference (the runtime's local engine):

```text
sonder-infer serve --port 11437 --backend llamacpp --model-dir /models --model orrery-150m-code.gguf
```

The llamacpp backend refuses to start without `--model`. A llamacpp model id is the
GGUF file name inside `--model-dir`, including the `.gguf` extension, so this model is
served as `orrery-150m-code.gguf` (the same form as `RUNTIME-FORMAT.md` section 7).

The model id the server reports in `/v1/sonder/health` `models[].id` is what you
bind in step 3. Chat and native tool calls need `tool_calling` in the model's (or
its backend's) `capabilities`; see [sonder-inference.md](sonder-inference.md).
FIM (`code_infill`) needs a sonder-infer server whose `/v1/sonder/health`
advertises `fim` for the bound model; see section 4.

Ollama (chat and tool calls only, through the `openai_compatible` provider
pointed at Ollama's `/v1` endpoint; Ollama is not a `sonder-inference` provider
and the `code_infill` tool needs Sonder Inference):

```text
ollama create orrery -f Modelfile
```

## 3. Bind a tier

Environment variables (read at startup; restart the runtime after changing them):

```text
SONDER_CODE_PROVIDER=sonder-inference
SONDER_INFERENCE_BASE_URL=http://127.0.0.1:11437
SONDER_INFERENCE_TIER_MODELS=code=orrery-150m-code.gguf
SONDER_INFERENCE_SAMPLING_DEFAULTS=on
```

* `SONDER_<TIER>_PROVIDER` picks the provider for a tier (`fast`, `general`,
  `code`, `reasoning`, `vision`, `security`, `creative`, `draft`);
  `SONDER_MODEL_BACKEND` sets it for all of them.
* `SONDER_INFERENCE_TIER_MODELS=tier=model[,tier=model]` maps tiers to server model
  ids; unmapped tiers use `SONDER_INFERENCE_MODEL` (default `default`).
* `SONDER_INFERENCE_SAMPLING_DEFAULTS=on` fills the Orrery sampling row for
  fields the caller left unset. These values are the runtime's own choice, not
  Orrery's: code models get temperature 0.2, top_p 0.95, top_k 40, repeat penalty
  1.05; general models get temperature 0.7, top_p 0.8 (the Qwen3 non-thinking
  chat values). Orrery's Modelfile only writes `PARAMETER stop` and
  `PARAMETER num_ctx`, and its `coder_chat.py` defaults to temperature 0.0
  (greedy), with top_p 0.95 only when sampling.
  It is off by default and applies to every tier bound to the provider.
  `SONDER_INFERENCE_SAMPLING_TABLE` replaces the built-in table.
* `SONDER_INFERENCE_NATIVE_TOOLS` (`auto`, `on`, `off`) overrides the
  `tool_calling` capability check.

A model id is matched as an Orrery id when it starts with `orrery` (also after
`/` or `:`), so `orrery-150m-code`, `orrery:latest` and `hf.co/org/orrery-1b-chat`
match; ids containing `code`, `coder` or `fim` get the code row.

## 4. Capabilities the runtime checks

The runtime reads the cached `/v1/sonder/health` document and fails closed:

* `tool_calling` (or `tools`, `native_tools`): native tool loop. Without it a
  request carrying `tools` is refused before any POST.
* `fim`: code infill. Without it `code_infill` fails with `code infill is not
  supported by sonder-inference ... does not advertise the 'fim' capability`.
  `SonderInferenceGateway.supports_fim(tier=..., model=...)` reports it.

**FIM needs a sonder-infer server that advertises `fim`.** The requirement is
the server capability, not a branch name. A sonder-infer build from `main` (as of
this writing) does not advertise a `fim` or `infill` capability (its backends
advertise embeddings, tool calling, multimodal and logprobs), its
`/v1/completions` rejects any `suffix` with `suffix is not supported by
sonder-inference`, and it has no `/infill` route. Against such a build the
runtime refuses `code_infill` before any POST, in
`SonderInferenceGateway._infill_here`, with `code infill is not supported by
sonder-inference at ... does not advertise the 'fim' capability`. Search logs
for that message; the Sonder Inference `suffix` error is never shown to the
user.

The Orrery FIM support for Sonder Inference was not on `main` when this was
written (it lived in an unmerged Sonder Inference working tree). Once a build
that contains it is deployed, it adds:

* a per-model `capabilities: ["fim"]` entry in `/v1/sonder/health` `models[]` and
  `/v1/models` `data[].sonder`, and a `capabilities` object with `"fim": true|false`
  in `/v1/sonder/identity`;
* `suffix` accepted on `POST /v1/completions` (replacing the refusal above);
* a `POST /infill` route;
* FIM text tokenized with `parse_special=false`.

That build advertises `fim` only once the model's descriptor is known, so the
model must be loaded: with the default eager load it is advertised after
startup; with `--lazy-models` only after the model's first request. The
backend-level `fim` is advertised only while some loaded model has FIM
vocabulary. Check `/v1/sonder/health` for `fim` on the bound model before
relying on `code_infill`.

The `/infill` fallback below is still not reached on that build, because it
accepts `suffix` on `/v1/completions`. The fallback runs only for a server that
serves `GET /v1/sonder/health`, advertises `fim` there, and refuses `suffix` on
`/v1/completions` with a suffix-specific 400. A plain llama-server does not
serve that health document, so the gateway marks it unavailable and
`code_infill` never reaches `/infill`. No such server exists today, so the
fallback cannot be reached in practice.

## 5. The `code_infill` tool

`code_infill(prefix, suffix="", language="", max_tokens=128, tier="code")` is an
MCP tool that writes no files but calls a model, so its permission grade is
`ask` (plan mode denies it). It posts
`POST /v1/completions` with `prompt=prefix` and `suffix=suffix` to the model
bound to `tier`; if the server rejects the `suffix` field it retries once on
`/infill` (only on a server that meets the conditions in section 4). Every
request carries the stop sequences `<bos>`, `<eos>`, `<|fim_pad|>` and
`<|file_sep|>` (`DEFAULT_INFILL_STOP`), following the Orrery spec
(RUNTIME-FORMAT.md sections 4 and 7). On Sonder Inference these are not an
effective bound: the middle normally ends at a `<bos>` control token, output is
detokenized with special tokens hidden, so the `<bos>` stop string cannot match
as text; `<eos>`, `<|fim_pad|>` and `<|file_sep|>` are already
end-of-generation tokens. In practice `max_tokens` (default 128) is the real
bound and the returned `text` can run into the next document, so trim it
client-side. This is a static reading of the Sonder Inference source, not
verified by a live run. Making `<bos>` end generation (an end-of-generation
token or stop-by-id) is a Sonder Inference design decision for its owner. The
tool exposes no `stop` parameter. It returns JSON with `text` (the generated middle),
`model`, `tier`, `finish_reason` and `endpoint`. `language` is an advisory label
echoed back; it is never added to the prompt, so the model sees exactly the
prefix and suffix. Limits: 200 000 characters per side, `max_tokens` 1 to 4096.

## Future: fine-tuning Orrery through the training pipeline (not implemented)

The personalisation pipeline cannot train Orrery today. What it would need:

* A training catalog entry. The pinned catalog and the hardware planner are keyed
  to three sizes, `1.5b`, `3b` and `7b` (`MODEL_ALIASES` in
  `application/training/hardware_planning.py`), each pinned to a Qwen2.5-Coder
  base revision in `scripts/qlora_train.py`; other sizes only plan inference.
  Orrery needs its own size keys and pinned revisions, or a schema that is not
  size-keyed.
* `trust_remote_code=False` is enforced (`domain/training/models.py`), so the
  checkpoint must load as stock `Qwen3ForCausalLM` from `transformers` with no
  custom modeling files; that is what the export target guarantees.
* LoRA target modules are fixed to `q_proj`, `k_proj`, `v_proj`, `o_proj`,
  `gate_proj`, `up_proj`, `down_proj` (`LORA_TARGET_MODULES`); they exist on
  `Qwen3ForCausalLM`, but the adapter-merge and GGUF re-export steps would need
  to be checked against Orrery's tokenizer (special ids 0-39) and chat template.
* Training data would have to be rendered with Orrery's ChatML/Hermes template,
  not the Qwen2.5-Coder instruct template the pipeline assumes.

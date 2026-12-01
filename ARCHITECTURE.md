# Sonder Runtime architecture

The authoritative plan for unfinished architecture and implementation work is
[`docs/architecture/SONDER-MASTER-IMPLEMENTATION-SPEC.md`](docs/architecture/SONDER-MASTER-IMPLEMENTATION-SPEC.md).
This document describes Sonder's current product boundary and high-level behavior;
the [behavior status](#behavior-status) table labels what is implemented,
experimental, proposed, degraded, or unsupported.

## What Sonder is

Worker liveness and work progress are distinct. Fleet progress deadlines
surface a silent lane without granting permission to kill a process or repeat
an uncertain effect. Shared filesystem advisory locks have bounded acquisition
and diagnostic process-identity sidecars. The lock inode remains persistent;
owner metadata is cleared on release. See the
[stall and recovery boundaries](docs/architecture/evidence/STALL-RECOVERY-2026-09-24.md)
for the concrete sites, configuration and bootstrap dependency decision.

Sonder is an AI runtime and orchestration system. It is not a foundation model,
a pretrained language model, or a repository of base-model weights.

Sonder owns the behavior around a model:

- model and execution-tier selection;
- prompt construction, conversation state, memory, and retrieval;
- guarded tools, grounding, activity evidence, Autopilot, and source improvement;
- hardware detection and inference/training planning;
- attended adapter training, validation, deployment, and rollback;
- the OpenAI-compatible API, MCP server, REPL, and mobile/desktop clients.

## What Sonder Inference does

Sonder Inference (`sonder-infer serve`) is the local model server used by
Sonder. Sonder Inference manages its local model store, loads the selected model
weights into system RAM and GPU VRAM, runs token inference (and capability-gated
embeddings and reranking), and returns model output to the Sonder runtime.

A name such as `sonder:latest` is a logical tier alias resolved by Sonder
Runtime to a model served by Sonder Inference (or an explicitly enabled hosted
provider). It is not a model implemented inside this repository. The runtime is
designed to route among compatible local models served by Sonder Inference or
explicitly enabled hosted models.

```text
Apps / API clients / REPL / MCP clients
                  |
                  v
Sonder Runtime
policy | memory | retrieval | tools | grounding | validation
                  |
                  v
Sonder Inference local model server
model storage | RAM/VRAM residency | inference
                  |
                  v
Base or personal model weights
```

## NPU utility accelerator

An optional local NPU path sits **below** the fast/code/general tiers as a
utility accelerator — never a fourth generative tier. A stdlib-only broker in
the server owns a restartable child worker; all vendor/onnxruntime imports and
native DLLs live only in that worker, spoken to over bounded JSONL stdio.
Execution-provider registration is discovered per process, but it is not
called hardware readiness. `utility_ready` requires any successfully loaded
compatible model session; the global `runtime_ready` flag additionally requires
explicit NPU-device attestation, while hardware detection remains a separate
host fact. Intel OpenVINO is constrained to `device_type=NPU`; Qualcomm QNN to
a pinned HTP backend. AMD VitisAI execution remains target-unverified because
that EP also serves non-Ryzen hardware and is not labeled NPU acceleration
without effective-device evidence. Windows ML is descriptor-only and DirectML
is not claimed as an NPU. The deterministic CPU simulator is test-hook-only.
Model bundles and vendor file options are user-provisioned, relative,
hash-pinned manifests; the runtime downloads nothing.

The shared runtime policy adds `npu: off | shadow | prefer` per capability
(default off). Prefer may pre-score only the ambiguous execution-routing band
with allowlist-validated scores and may serve embeddings only for the exact
pinned vector space; every miss falls back to the existing local path.
Accelerator failure never triggers a cloud fallback or changes host policy.
The worker receives an exact-name environment allowlist, hashes the bytes
loaded by vendor runtimes, snapshots path-valued assets into a broker-owned
read-only stage, rejects oversized bundles before allocation, and
disables implicit CPU fallback for NPU sessions. Every protocol response is
RSS-checked, and teardown contains descendants with a Windows Job Object or
POSIX process group. The worker still runs as the same OS user and is failure
isolation, not a security sandbox. Embedding substitution additionally binds
model, serving revision, and expected dimension; simulator output and
accelerator-specific truncation cannot enter a production vector space; the
legacy embedder's established context cap remains upstream. Full bounded hashes
bind each loaded session, while cheap source fingerprints protect the inference
hot path; restart or reload hashes all bytes again. See [NPU.md](NPU.md).

## Model and adapter lifecycle

1. Sonder detects system RAM, GPU runtime, VRAM, and workload settings.
2. The runtime recommends an inference model independently from a training plan.
3. Sonder Inference loads the selected inference model from its model store and
   serves it.
4. Normal learning stores grounded interactions, outcomes, memories, and lessons;
   this changes runtime context, not base weights.
5. Only an explicit attended training command launches QLoRA/LoRA through the
   Hugging Face Transformers, PEFT, and bitsandbytes training stack.
6. The training stack freezes the base and updates real adapter weights.
7. llama.cpp tooling converts the validated adapter to a GGUF artifact
   compatible with Sonder Inference.
8. Sonder registers and validates `sonder-personal:latest`, then updates runtime
   tiers only after loading and inference checks pass.
9. Rollback returns routing to `sonder:latest`; checkpoints and installed models
   are preserved.

Sonder Inference serves the deployed result, but it does not perform adapter
training. The QLoRA optimization loop is supervised by Sonder Runtime and
executed by the Hugging Face/PEFT training stack.

## Storage boundaries

- Source code: this Git repository.
- Runtime state, memory, ledgers, and backups: the per-user Sonder state home.
- Base model and embedding artifacts: Sonder Inference's model store or a
  separately built sealed engine bundle.
- Training checkpoints and adapters: the configured Sonder training output
  directory.
- Secrets: environment/configuration and private per-user state, never model
  aliases or source-controlled manifests.

See [TRAINING.md](TRAINING.md), [MOBILE_HOST_CONTROL.md](MOBILE_HOST_CONTROL.md),
and [SELFMOD.md](SELFMOD.md) for the guarded lifecycle details.

## Behavior status

Labels follow the [documentation status vocabulary](docs/architecture/DOCUMENT-AUTHORITY-INDEX.md#documentation-status-vocabulary). Unfinished
implementation work is tracked only in the
[master implementation specification](docs/architecture/SONDER-MASTER-IMPLEMENTATION-SPEC.md).

| Behavior | Status | Boundary |
|---|---|---|
| Local-first orchestration around a Sonder Inference model server | Implemented | Sonder is not a foundation model and ships no base weights (CORE-001). |
| Hosted or cloud model tiers | Implemented | Opt-in only; a cloud-tier prompt leaves the machine only after `SONDER_ALLOW_CLOUD=1` (CORE-004). |
| NPU utility accelerator (`npu` modes `shadow` and `prefer`) | Experimental | Default off, below the generative tiers, and every miss falls back to the local path (MODEL-010). |
| AMD VitisAI NPU execution | Degraded | Target-unverified; not labeled NPU acceleration without effective-device evidence. |
| Windows ML or DirectML as NPU execution | Unsupported | Windows ML is descriptor-only and DirectML is not claimed as an NPU. |
| Adapter training inside Sonder Inference | Unsupported | Sonder Inference serves the deployed result; the Hugging Face/PEFT stack trains the adapter. |
| Tier-bound generation and capability-gated embeddings through Sonder Inference | Implemented | Default local backend for REPL, HTTP, A2A, MCP, agents, workbench, autopilot, fleet, ensembles, web research, and embeddings; local Ollama backend is retired ([sonder-inference-provider](docs/architecture/sonder-inference-provider.md)). |
| Observatory live telemetry producer and ecosystem status routes | Experimental | Admin-gated, content-free, bounded ring; browser origins only via `SONDER_OBSERVATORY_ORIGINS`. |
| One packaged implementation path with no root-level business modules or compatibility shims | Proposed | ARCH-002, ARCH-003, and CORE-005 track removal of the remaining root modules and aliases. |

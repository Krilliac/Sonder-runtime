"""Offline launch planning for provisioned Orrery-MoE-8x1 GGUF backbones."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath
from typing import Mapping

from sonder_runtime.domain.gpu_admission import (
    ORRERY_8X1_VRAM_LIMIT_BYTES,
    HostMemoryReading,
    Orrery8x1Placement,
    Orrery8x1Tier,
    select_orrery_8x1_placement,
)

_TENSOR_DEVICE_EXTRA = frozenset("._:-")


def _is_valid_tensor_device(value: str) -> bool:
    return (
        1 <= len(value) <= 64
        and value[0].isascii()
        and value[0].isalnum()
        and all((ch.isascii() and ch.isalnum()) or ch in _TENSOR_DEVICE_EXTRA for ch in value)
    )


@dataclass(frozen=True, slots=True)
class Orrery8x1Launch:
    placement: Orrery8x1Placement
    argv: tuple[str, ...]


def plan_orrery_8x1_launch(
    *,
    num_ctx: int,
    gpu_free_bytes: int,
    host: HostMemoryReading | None,
    backbones: Mapping[Orrery8x1Tier, PurePath],
    gpu_index: int,
    tensor_device: str,
) -> Orrery8x1Launch | None:
    """Build native SI argv using a snapshot of the target's free resources.

    The caller supplies provisioned GGUF-only artifacts (no auto-discovered
    CPLM companion), the logical SI GPU index and the native backend device
    token for that same GPU. CPU expert placement requires ClassLRU support.
    This planner performs no inventory queries, file reads or process starts.
    """
    if type(gpu_index) is not int or gpu_index < 0:
        raise ValueError("gpu_index must be a non-negative integer")
    if not isinstance(tensor_device, str) or not _is_valid_tensor_device(tensor_device):
        raise ValueError("tensor_device must be a single backend device token")
    placement = select_orrery_8x1_placement(
        num_ctx=num_ctx,
        gpu_free_bytes=gpu_free_bytes,
        host=host,
        available_tiers=backbones,
    )
    if placement is None:
        return None
    model = backbones[placement.tier]
    if not isinstance(model, PurePath) or model.suffix.lower() != ".gguf":
        raise ValueError("the selected backbone must be a GGUF path")
    model_arg = model.as_posix()
    if model_arg.startswith("-") or "\x00" in model_arg:
        raise ValueError("the selected backbone path is not a valid argv value")
    return Orrery8x1Launch(
        placement,
        (
            "sonder-infer",
            "serve",
            "--backend",
            "llamacpp",
            "--model",
            model_arg,
            "--device",
            f"gpu:{gpu_index}",
            "--gpu-layers",
            "-1",
            "--context-length",
            str(placement.num_ctx),
            "--slots",
            "1",
            "--batch-size",
            "128",
            "--ubatch-size",
            "128",
            "--flash-attn",
            "on",
            "--cache-type-k",
            "f16",
            "--cache-type-v",
            "f16",
            "--no-mmap",
            "--no-prefix-cache",
            "--cache-ram-mib",
            "0",
            "--max-resident-vram-mib",
            str(ORRERY_8X1_VRAM_LIMIT_BYTES // (1 << 20)),
            "--tensor-override",
            rf"^token_embd\.weight$={tensor_device}",
            "--moe-experts",
            "cpu" if placement.offload_experts else "gpu",
            "--moe-cache-mib",
            str(placement.expert_cache_mib),
        ),
    )

"""Offline tests for Wave-29 Orrery-MoE-8x1 GPU/commit admission and launch planning."""
from __future__ import annotations

from pathlib import PurePosixPath

import pytest

from runtime.sonder_doctor import summarize_orrery_8x1_offline_launch
from sonder_runtime.adapters.inference.orrery_8x1_launch import plan_orrery_8x1_launch
from sonder_runtime.domain.gpu_admission import (
    HostMemoryReading,
    Orrery8x1Tier,
    estimate_orrery_8x1_placement,
    select_orrery_8x1_placement,
)

GIB = 1 << 30


def _host(phys_gib: float, commit_gib: float, *, enforced: bool = True) -> HostMemoryReading:
    p = int(phys_gib * GIB)
    c = int(commit_gib * GIB)
    return HostMemoryReading(
        available_physical_bytes=p,
        total_physical_bytes=max(p, 31 * GIB),
        commit_available_bytes=c,
        commit_limit_bytes=max(c, 36 * GIB),
        commit_enforced=enforced,
    )


def _all_backbones() -> dict[Orrery8x1Tier, PurePosixPath]:
    return {
        Orrery8x1Tier.BF16: PurePosixPath("/models/orrery-8x1-bf16.gguf"),
        Orrery8x1Tier.Q8_0: PurePosixPath("/models/orrery-8x1-q8_0.gguf"),
        Orrery8x1Tier.Q4_K_M: PurePosixPath("/models/orrery-8x1-q4_k_m.gguf"),
    }


def test_estimate_orrery_8x1_placement_matches_wave28_boundaries() -> None:
    bf16_4k = estimate_orrery_8x1_placement(Orrery8x1Tier.BF16, num_ctx=4096)
    assert bf16_4k.offload_experts is False
    assert bf16_4k.expert_cache_mib == 0
    assert bf16_4k.vram_bytes < int(14.5 * GIB)

    bf16_32k_full = estimate_orrery_8x1_placement(Orrery8x1Tier.BF16, num_ctx=32768)
    assert bf16_32k_full.vram_bytes > int(14.5 * GIB)

    bf16_32k_hybrid = estimate_orrery_8x1_placement(
        Orrery8x1Tier.BF16, num_ctx=32768, offload_experts=True
    )
    assert bf16_32k_hybrid.offload_experts is True
    assert bf16_32k_hybrid.expert_cache_mib == 2688
    assert bf16_32k_hybrid.vram_bytes < int(14.5 * GIB)
    assert bf16_32k_hybrid.cold_host_bytes < 27 * GIB


def test_select_and_plan_orrery_8x1_launch_respects_27gib_commit_and_no_mmap() -> None:
    backbones = _all_backbones()
    vram = int(15 * GIB)

    # Through 16K: BF16 full GPU residency selected.
    full_16k = plan_orrery_8x1_launch(
        num_ctx=16384,
        gpu_free_bytes=vram,
        host=_host(20, 20),
        backbones=backbones,
        gpu_index=0,
        tensor_device="CUDA0",
    )
    assert full_16k is not None
    assert full_16k.placement.tier is Orrery8x1Tier.BF16
    assert full_16k.placement.offload_experts is False
    assert "--no-mmap" in full_16k.argv
    assert "--moe-experts" in full_16k.argv
    assert full_16k.argv[full_16k.argv.index("--moe-experts") + 1] == "gpu"

    # 32K at exact 27 GiB commit headroom: BF16 hybrid selected (--moe-cache-mib 2688).
    hybrid_32k = summarize_orrery_8x1_offline_launch(
        num_ctx=32768,
        gpu_free_bytes=vram,
        host=_host(28, 27),
        backbones=backbones,
        gpu_index=0,
        tensor_device="CUDA0",
    )
    assert hybrid_32k is not None
    assert hybrid_32k["tier"] == "BF16"
    assert hybrid_32k["offload_experts"] is True
    assert hybrid_32k["expert_cache_mib"] == 2688
    assert hybrid_32k["no_mmap"] is True

    # 32K at 1 byte below 27 GiB enforced commit: falls back to Q8_0 full GPU.
    below_27 = HostMemoryReading(
        available_physical_bytes=28 * GIB,
        total_physical_bytes=31 * GIB,
        commit_available_bytes=27 * GIB - 1,
        commit_limit_bytes=36 * GIB,
        commit_enforced=True,
    )
    q8 = select_orrery_8x1_placement(
        num_ctx=32768, gpu_free_bytes=vram, host=below_27, available_tiers=backbones
    )
    assert q8 is not None
    assert q8.tier is Orrery8x1Tier.Q8_0

    # Tight 10 GiB host budget: selects Q4_K_M.
    q4 = select_orrery_8x1_placement(
        num_ctx=32768, gpu_free_bytes=vram, host=_host(10, 10), available_tiers=backbones
    )
    assert q4 is not None
    assert q4.tier is Orrery8x1Tier.Q4_K_M

    # Insufficient VRAM refuses all tiers cleanly.
    assert (
        plan_orrery_8x1_launch(
            num_ctx=32768,
            gpu_free_bytes=2 * GIB,
            host=_host(28, 28),
            backbones=backbones,
            gpu_index=0,
            tensor_device="CUDA0",
        )
        is None
    )


def test_plan_orrery_8x1_launch_rejects_malformed_inputs() -> None:
    backbones = _all_backbones()
    host = _host(28, 28)

    for bad_dev in ("", "-bad", "CUDA0;rm", "CUDA0\n", "a" * 65, "λ0"):
        with pytest.raises(ValueError, match="tensor_device"):
            plan_orrery_8x1_launch(
                num_ctx=4096,
                gpu_free_bytes=15 * GIB,
                host=host,
                backbones=backbones,
                gpu_index=0,
                tensor_device=bad_dev,
            )

    with pytest.raises(ValueError, match="gpu_index"):
        plan_orrery_8x1_launch(
            num_ctx=4096,
            gpu_free_bytes=15 * GIB,
            host=host,
            backbones=backbones,
            gpu_index=True,
            tensor_device="CUDA0",
        )

    with pytest.raises(ValueError, match="GGUF"):
        plan_orrery_8x1_launch(
            num_ctx=4096,
            gpu_free_bytes=15 * GIB,
            host=host,
            backbones={Orrery8x1Tier.BF16: PurePosixPath("/models/not_gguf.bin")},
            gpu_index=0,
            tensor_device="CUDA0",
        )

    with pytest.raises(ValueError, match="argv"):
        plan_orrery_8x1_launch(
            num_ctx=4096,
            gpu_free_bytes=15 * GIB,
            host=host,
            backbones={Orrery8x1Tier.BF16: PurePosixPath("--evil.gguf")},
            gpu_index=0,
            tensor_device="CUDA0",
        )

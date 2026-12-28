"""CPU-only ``sonder.igpu.lease/1`` HMAC-SHA256 lease broker/verifier.

Ported from Wave-23 ``lane08`` (``lease_protocol.py``). Implements canonical
sorted flat ASCII JSON ``sonder.igpu.lease/1`` token issuance & verification
with exact wire parity against C++17 ``IgpuLeaseVerifier``. Binds the
``igpu_canary_preflight.py`` 6-gate receipt SHA-256 and refuses
``READY_DRY_RUN`` fail-closed. Zero device APIs or ``mmap`` usage.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from typing import cast

PROTOCOL = "sonder.igpu.lease/1"
DOMAIN = b"sonder.igpu.lease/1\n"
MAX_BYTES = 8192
MAX_INTEGER = (1 << 53) - 1
GATES: tuple[str, ...] = (
    "training_lease_free",
    "zero_kfd_holders",
    "vulkan_icd_sha256_pinned",
    "luid_pci_bdf_singleton_match",
    "uma_budget_headroom",
    "cpu_parity_cosine",
)
TOKEN_KEYS: frozenset[str] = frozenset((
    "adapter_uuid",
    "broker_session",
    "device_id",
    "device_policy",
    "evidence_sha256",
    "expires_mono_ms",
    "expires_wall_ms",
    "gate_receipt_sha256",
    "icd_sha256",
    "integrated",
    "isolated_adapter_count",
    "issued_mono_ms",
    "issued_wall_ms",
    "kfd_holders",
    "lease_epoch",
    "live_startup_authorized",
    "luid",
    "mac",
    "nonce",
    "pci_bdf",
    "protocol",
    "require_igpu_isolation",
    "six_gates_passed",
    "state",
    "training_lease_free",
    "uma_budget_mib",
    "vendor_id",
    "worker_sha256",
))
CONTEXT_KEYS: frozenset[str] = frozenset((
    "adapter_uuid",
    "broker_session",
    "device_id",
    "evidence_sha256",
    "exclusive_lease_held",
    "gate_receipt_sha256",
    "icd_sha256",
    "kfd_holders",
    "lease_epoch",
    "luid",
    "nonce",
    "now_mono_ms",
    "now_wall_ms",
    "observed_adapter_uuid",
    "observed_device_id",
    "observed_integrated",
    "observed_luid",
    "observed_pci_bdf",
    "observed_vendor_id",
    "observed_adapter_count",
    "pci_bdf",
    "training_lease_free",
    "uma_available_mib",
    "uma_budget_mib",
    "uma_reserve_mib",
    "worker_sha256",
))
STRINGS: frozenset[str] = frozenset((
    "adapter_uuid",
    "broker_session",
    "device_policy",
    "evidence_sha256",
    "gate_receipt_sha256",
    "icd_sha256",
    "luid",
    "mac",
    "nonce",
    "pci_bdf",
    "protocol",
    "state",
    "worker_sha256",
    "observed_adapter_uuid",
    "observed_luid",
    "observed_pci_bdf",
))
BOOLEANS: frozenset[str] = frozenset((
    "exclusive_lease_held",
    "integrated",
    "live_startup_authorized",
    "require_igpu_isolation",
    "six_gates_passed",
    "training_lease_free",
    "observed_integrated",
))
_HEX_LOWER = frozenset("0123456789abcdef")
_BDF_RE = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-1][0-9a-f]\.[0-7]")


def canonical(value: object) -> bytes:
    """Serialize ``value`` as canonical sorted flat ASCII JSON without whitespace."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result


def _parse(raw: bytes, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("size")
    value: object = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)
    if not isinstance(value, dict) or set(value) != keys or canonical(value) != raw:
        raise ValueError("canonical schema")
    typed = cast(dict[str, object], value)
    for name, field_val in typed.items():
        if name in STRINGS:
            if type(field_val) is not str or not 1 <= len(field_val) <= 128:
                raise ValueError("string")
            if any(ord(char) < 32 or ord(char) > 126 or char in '\\"' for char in field_val):
                raise ValueError("ascii")
        elif name in BOOLEANS:
            if type(field_val) is not bool:
                raise ValueError("boolean")
        elif type(field_val) is not int or not 0 <= field_val <= MAX_INTEGER:
            raise ValueError("integer")
    return typed


def _hex(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and _HEX_LOWER.issuperset(value)
    )


def _bdf(value: object) -> bool:
    return isinstance(value, str) and bool(_BDF_RE.fullmatch(value))


def sign_lease_token(token: Mapping[str, object], key: bytes) -> bytes:
    """Issue canonical HMAC-SHA256-signed ``sonder.igpu.lease/1`` token bytes.

    Refuses keys != 32 bytes or non-READY_LIVE / dry-run tokens fail-closed.
    """
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("lease signing key must be 32 bytes")
    payload = dict(token)
    payload.pop("mac", None)
    if payload.get("protocol") != PROTOCOL or payload.get("state") != "READY_LIVE":
        raise ValueError("refusing to sign non-READY_LIVE lease token")
    if set(payload) | {"mac"} != TOKEN_KEYS:
        raise ValueError("token fields do not match sonder.igpu.lease/1 schema")
    mac_hex = hmac.new(key, DOMAIN + canonical(payload), hashlib.sha256).hexdigest()
    payload["mac"] = mac_hex
    raw = canonical(payload)
    if len(raw) > MAX_BYTES:
        raise ValueError("signed lease token exceeds 8192 bytes")
    return raw


class IgpuLeaseVerifier:
    """Verifier inputs must originate in the broker trust boundary."""

    @staticmethod
    def verify(token_bytes: bytes, context_bytes: bytes, key: bytes) -> bool:
        try:
            if not isinstance(key, bytes) or len(key) != 32:
                return False
            token = _parse(token_bytes, TOKEN_KEYS)
            context = _parse(context_bytes, CONTEXT_KEYS)
            tag = token.pop("mac")
            if not _hex(tag, 64):
                return False
            tag_str = cast(str, tag)
            expected = hmac.new(key, DOMAIN + canonical(token), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(tag_str, expected):
                return False
            if token["protocol"] != PROTOCOL or token["state"] != "READY_LIVE":
                return False
            if token["device_policy"] != "igpu-only":
                return False
            if not all(
                token[name] is True
                for name in (
                    "integrated",
                    "live_startup_authorized",
                    "require_igpu_isolation",
                    "six_gates_passed",
                    "training_lease_free",
                )
            ):
                return False
            if context["exclusive_lease_held"] is not True or context["training_lease_free"] is not True:
                return False
            if token["kfd_holders"] != 0 or context["kfd_holders"] != 0:
                return False
            for name in (
                "adapter_uuid",
                "broker_session",
                "device_id",
                "evidence_sha256",
                "gate_receipt_sha256",
                "icd_sha256",
                "lease_epoch",
                "luid",
                "nonce",
                "pci_bdf",
                "uma_budget_mib",
                "worker_sha256",
            ):
                if token[name] != context[name]:
                    return False
            for name in ("evidence_sha256", "gate_receipt_sha256", "icd_sha256", "worker_sha256"):
                if not _hex(token[name], 64):
                    return False
            for name in ("adapter_uuid", "broker_session", "nonce"):
                val = token[name]
                if not _hex(val, 32) or val == "0" * 32:
                    return False
            luid = token["luid"]
            if not _hex(luid, 16) or luid == "0" * 16 or not _bdf(token["pci_bdf"]):
                return False
            lease_epoch = cast(int, token["lease_epoch"])
            device_id = cast(int, token["device_id"])
            if lease_epoch == 0 or not 0 < device_id <= 65535:
                return False
            if token["vendor_id"] != 0x1002 or token["isolated_adapter_count"] != 1:
                return False
            if context["observed_adapter_count"] != 1 or context["observed_vendor_id"] != 0x1002:
                return False
            if context["observed_integrated"] is not True:
                return False
            for name in ("adapter_uuid", "device_id", "pci_bdf", "luid"):
                if context["observed_" + name] != token[name]:
                    return False
            uma_budget = cast(int, token["uma_budget_mib"])
            uma_available = cast(int, context["uma_available_mib"])
            uma_reserve = cast(int, context["uma_reserve_mib"])
            if uma_budget == 0:
                return False
            if uma_available < uma_budget + uma_reserve:
                return False
            ages: list[int] = []
            ttls: list[int] = []
            for clock in ("wall", "mono"):
                issued = cast(int, token["issued_" + clock + "_ms"])
                expires = cast(int, token["expires_" + clock + "_ms"])
                now = cast(int, context["now_" + clock + "_ms"])
                if not issued <= now < expires or not 0 < expires - issued <= 30000:
                    return False
                ages.append(now - issued)
                ttls.append(expires - issued)
            return ttls[0] == ttls[1] and abs(ages[0] - ages[1]) <= 1000
        except (ValueError, TypeError, UnicodeError, KeyError, OverflowError, RecursionError):
            return False


def canary_receipt_allows_live(
    receipt: Mapping[str, object],
    *,
    trusted_receipt_sha256: str | None = None,
) -> bool:
    """Bridge consumes only a separately authenticated live 6-gate broker receipt.

    ``igpu_canary_preflight.py`` offline evaluations emit ``READY_DRY_RUN`` with
    ``dry_run=True`` and MUST fail this gate even when the digest matches.
    """
    if not isinstance(trusted_receipt_sha256, str) or not _hex(trusted_receipt_sha256, 64):
        return False
    try:
        actual = hashlib.sha256(canonical(receipt)).hexdigest()
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return False
    if not hmac.compare_digest(actual, trusted_receipt_sha256):
        return False
    if not isinstance(receipt, Mapping):
        return False
    if (
        receipt.get("state") != "READY_LIVE"
        or receipt.get("dry_run") is not False
        or receipt.get("live_start_authorized") is not True
        or receipt.get("evidence_fresh") is not True
    ):
        return False
    gates = receipt.get("gates")
    if type(gates) is not dict:
        return False
    gates_dict = cast(dict[str, object], gates)
    return set(gates_dict) == set(GATES) and all(gates_dict[name] is True for name in GATES)


def verify_live_admission(
    token_bytes: bytes,
    context_bytes: bytes,
    key: bytes,
    receipt: Mapping[str, object],
) -> bool:
    """Compose signed lease verification with the authenticated 6-gate receipt."""
    if not IgpuLeaseVerifier.verify(token_bytes, context_bytes, key):
        return False
    try:
        context = _parse(context_bytes, CONTEXT_KEYS)
    except (ValueError, TypeError, UnicodeError, KeyError, OverflowError, RecursionError):
        return False
    trusted_sha = cast(str, context["gate_receipt_sha256"])
    return canary_receipt_allows_live(receipt, trusted_receipt_sha256=trusted_sha)


__all__ = [
    "BOOLEANS",
    "CONTEXT_KEYS",
    "DOMAIN",
    "GATES",
    "IgpuLeaseVerifier",
    "MAX_BYTES",
    "MAX_INTEGER",
    "PROTOCOL",
    "STRINGS",
    "TOKEN_KEYS",
    "canary_receipt_allows_live",
    "canonical",
    "sign_lease_token",
    "verify_live_admission",
]

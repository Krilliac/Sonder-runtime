"""Fast, read-only, header-only Orrery/CPLM sidecar readiness check.

Reads strictly the 8-byte safetensors header length plus the bounded JSON
header (<= 4 MiB). Never reads tensor body bytes and never calls ``mmap``.
Refuses symlinks or reparse points pointing outside the sidecar's parent
directory and scrubs all emitted details and hints.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import stat
import struct
from collections.abc import Callable, Mapping
from pathlib import Path

from sonder_runtime.domain.doctor_status import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_SKIPPED,
    STATUS_WARN,
)
from sonder_runtime.domain.security.redaction import redact_text

MAX_HEADER_BYTES = 4 * 1024 * 1024  # 4 MiB cap
MAX_RANS_BLOB_BYTES = 16 * 1024 * 1024  # 16 MiB cap
RANS_V1_MAGIC = b"OCSR14\x00\x01"
RANS_V1_HEADER_BYTES = 108
RANS_V1_VOCAB_SIZE = 32768
RANS_V1_MODE_ANS = 5
_OCSR14_HEADER_STRUCT = struct.Struct("<8s9I32s32s")
RANS_V1_TENSOR_NAME = "cplm_head.lex_rans_v1_blob"
VALID_LEX_FORMATS = frozenset({"csr_v1", "dense_v1", "rans_v1"})
REQUIRED_METADATA_KEYS = (
    "orrery_cplm_dim",
    "orrery_cplm_use_induction",
    "orrery_cplm_use_novel_lexical_mem",
)
ENV_MODEL_PATH = "SONDER_ORRERY_MODEL_PATH"
ENV_CPLM_SIDECAR = "SONDER_CPLM_SIDECAR_PATH"
SIDECAR_SUFFIX = ".cplm.safetensors"
_GATE_TENSOR_NAME = "cplm_head.novel_lex_gate_proj.weight"
_FORBIDDEN_RANS_MORPH_TENSORS = frozenset({
    "cplm_head.morph_stem_of_tok",
    "cplm_head.morph_indptr",
    "cplm_head.morph_members",
    "morph_stem_of_tok",
    "morph_indptr",
    "morph_members",
})
_OPTIONAL_RANS_SHA256_KEYS = (
    "orrery_cplm_lex_receipt_sha256",
    "orrery_cplm_lex_rans_blob_sha256",
    "orrery_cplm_lex_rans_tokenizer_sha256",
    "orrery_cplm_lex_content_sha256",
)
_REPARSE_ATTR = 0x400
_BOOL_TRUE = frozenset({"1"})
_BOOL_FALSE = frozenset({"0"})
_HEX_LOWER = frozenset("0123456789abcdef")
_DTYPE_ITEMSIZE: dict[str, int] = {
    "BOOL": 1,
    "U8": 1,
    "I8": 1,
    "U16": 2,
    "I16": 2,
    "F16": 2,
    "BF16": 2,
    "U32": 4,
    "I32": 4,
    "F32": 4,
    "U64": 8,
    "I64": 8,
    "F64": 8,
}
_MAX_TENSOR_BYTES = 16 * 1024 * 1024 * 1024  # 16 GiB sanity cap per tensor


def _is_sha256_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and len(value) == 64
        and _HEX_LOWER.issuperset(value.lower())
    )


def _expected_novel_lex_gate_width(
    *,
    use_dirichlet_backoff: bool = False,
    use_mkn_backoff: bool = False,
    use_skip_bigram: bool = False,
    use_rich_lex_gate: bool = False,
) -> int:
    """Exact ``CPLMPointerHead.novel_lex_gate_proj`` input width (base 12 + mode extras)."""
    del use_mkn_backoff  # cardinality-only M1/M3 and raw B3 share 2/3 extras; rich adds 6/9
    if use_dirichlet_backoff:
        extra = 6 if use_skip_bigram else 4
        if use_rich_lex_gate:
            extra += 3 if use_skip_bigram else 2
        return 12 + extra
    if use_rich_lex_gate:
        return 12 + (9 if use_skip_bigram else 6)
    return 12 + (3 if use_skip_bigram else 2)


def _safe_tname(name: str) -> str:
    import unicodedata

    cleaned = "".join(
        " " if unicodedata.category(ch) in ("Zl", "Zp") else ch
        for ch in name
        if unicodedata.category(ch) not in ("Cc", "Cf")
    )
    return cleaned[:128]


def _parse_data_offsets(value: object, *, allow_empty: bool = False) -> tuple[int, int] | None:
    if not isinstance(value, list) or len(value) != 2:
        return None
    start, end = value[0], value[1]
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, int)
        or not isinstance(end, int)
        or start < 0
        or (end < start if allow_empty else end <= start)
    ):
        return None
    return start, end


def _reject_nonfinite_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _scrub(text: str, redactor: Callable[[str], str] | None) -> str:
    out = redact_text(text)
    if redactor is not None:
        out = redactor(out)
    return redact_text(out)


def _basename(path: Path) -> str:
    return path.name or "sidecar.cplm.safetensors"


def _parse_bool_meta(value: object) -> bool | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped in _BOOL_TRUE:
            return True
        if stripped in _BOOL_FALSE:
            return False
    return None


def _parse_positive_int_meta(value: object) -> int | None:
    if isinstance(value, str):
        stripped = value.strip()
        if 1 <= len(stripped) <= 32 and stripped.isascii() and stripped.isdigit():
            try:
                parsed = int(stripped)
            except ValueError:
                return None
            return parsed if parsed > 0 else None
    return None


def _parse_shape(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, list):
        return None
    dims: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            return None
        dims.append(item)
    return tuple(dims)


def _resolve_target(
    config: object | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path | None, str]:
    """Return ``(sidecar_path, source_kind)`` where source_kind is explicit|model|none."""
    source = os.environ if env is None else env
    explicit = str(source.get(ENV_CPLM_SIDECAR, "") or "").strip()
    if explicit:
        return Path(explicit).expanduser(), "explicit"
    model_raw = str(source.get(ENV_MODEL_PATH, "") or "").strip()
    if not model_raw and config is not None:
        cfg_model = str(getattr(getattr(config, "inference", None), "model", "") or "").strip()
        if cfg_model.lower().endswith(".gguf") or cfg_model.lower().endswith(SIDECAR_SUFFIX):
            model_raw = cfg_model
    if not model_raw:
        return None, "none"
    if model_raw.lower().endswith(SIDECAR_SUFFIX):
        return Path(model_raw).expanduser(), "explicit"
    return Path(f"{model_raw}{SIDECAR_SUFFIX}").expanduser(), "model"


def _format_shape(shape: tuple[int, ...] | None) -> str:
    if shape is None:
        return "None"
    if len(shape) > 8:
        return f"rank-{len(shape)} shape"
    return str(shape)


def _open_safe_header_fd(path: Path) -> tuple[int | None, int, str]:
    """Validate path safety (in-parent confinement, no escaping link) and open read-only."""
    if not path.name.lower().endswith(".safetensors"):
        return None, 0, "sidecar path must end with .safetensors"
    try:
        parent_abs = os.path.normcase(os.path.abspath(str(path.parent)))
        abs_p = os.path.normcase(os.path.abspath(str(path)))
    except OSError as exc:
        return None, 0, f"cannot resolve sidecar path ({exc.__class__.__name__})"
    parent_abs_pfx = parent_abs.rstrip(os.sep) + os.sep
    if not abs_p.startswith(parent_abs_pfx):
        return None, 0, "sidecar resolves outside parent directory"
    try:
        info = os.lstat(abs_p)
    except FileNotFoundError:
        return None, 0, "missing"
    except OSError as exc:
        return None, 0, f"unreadable sidecar ({exc.__class__.__name__})"

    is_junction = hasattr(os.path, "isjunction") and os.path.isjunction(abs_p)
    is_link = (
        os.path.islink(abs_p)
        or is_junction
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)
    )
    try:
        parent_real = os.path.normcase(os.path.realpath(parent_abs))
        target_real = os.path.normcase(os.path.realpath(abs_p))
    except OSError as exc:
        return None, 0, f"cannot resolve sidecar path ({exc.__class__.__name__})"
    parent_prefix = parent_real.rstrip(os.sep) + os.sep
    if not target_real.startswith(parent_prefix):
        if is_link:
            return None, 0, "symlink or reparse point points outside parent directory"
        return None, 0, "sidecar resolves outside parent directory"

    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(target_real, flags)
    except OSError as exc:
        return None, 0, f"cannot open sidecar ({exc.__class__.__name__})"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None, 0, "sidecar is not a regular file"
        return fd, int(st.st_size), ""
    except OSError as exc:
        os.close(fd)
        return None, 0, f"cannot stat sidecar ({exc.__class__.__name__})"


def _read_exact(fd: int, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_header_and_rans_prefix(
    path: Path,
) -> tuple[dict[str, object] | None, bytes | None, int, int, str]:
    """Read header and (for ``rans_v1``) peek only 8 magic bytes on the same fd."""
    fd, file_size, error = _open_safe_header_fd(path)
    if fd is None:
        return None, None, 0, 0, error
    rans_prefix: bytes | None = None
    header_len = 0
    try:
        if file_size < 8:
            return None, None, 0, file_size, "truncated safetensors header length"
        len_bytes = _read_exact(fd, 8)
        if len(len_bytes) != 8:
            return None, None, 0, file_size, "truncated safetensors header length"
        (header_len,) = struct.unpack("<Q", len_bytes)
        if header_len == 0:
            return None, None, 0, file_size, "empty safetensors header"
        if header_len > MAX_HEADER_BYTES:
            return None, None, 0, file_size, "safetensors header exceeds 4 MiB cap"
        if 8 + header_len > file_size:
            return None, None, 0, file_size, "truncated safetensors header body"
        raw_header = _read_exact(fd, header_len)
        if len(raw_header) != header_len:
            return None, None, 0, file_size, "truncated safetensors header body"
        try:
            parsed = json.loads(
                raw_header.decode("utf-8"),
                parse_constant=_reject_nonfinite_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            return None, None, 0, file_size, f"corrupt safetensors header JSON ({exc.__class__.__name__})"
        if not isinstance(parsed, dict):
            return None, None, 0, file_size, "safetensors header root must be a JSON object"
        meta_raw = parsed.get("__metadata__")
        lex_raw = meta_raw.get("orrery_cplm_lex_format") if isinstance(meta_raw, Mapping) else None
        if isinstance(lex_raw, str) and lex_raw.strip() == "rans_v1":
            blob_entry = parsed.get(RANS_V1_TENSOR_NAME)
            offsets = (
                _parse_data_offsets(blob_entry.get("data_offsets"))
                if isinstance(blob_entry, Mapping)
                else None
            )
            if offsets is not None:
                start, end = offsets
                span = end - start
                if 8 <= span <= MAX_RANS_BLOB_BYTES and 8 + header_len + end <= file_size:
                    os.lseek(fd, 8 + header_len + start, os.SEEK_SET)
                    rans_prefix = _read_exact(fd, min(span, RANS_V1_HEADER_BYTES))
        return parsed, rans_prefix, header_len, file_size, ""
    finally:
        os.close(fd)


def read_safetensors_header_only(path: Path) -> tuple[dict[str, object] | None, str]:
    """Read and parse only the bounded JSON header of a ``.safetensors`` file."""
    parsed, _prefix, _hlen, _fsize, error = _read_header_and_rans_prefix(path)
    return parsed, error


def _validate_rans_v1(
    header: Mapping[str, object],
    meta_raw: Mapping[object, object],
    *,
    rans_prefix: bytes | None = None,
    header_len: int | None = None,
    file_size: int | None = None,
) -> tuple[list[str], dict[str, object]]:
    errors: list[str] = []
    blob_entry = header.get(RANS_V1_TENSOR_NAME)
    blob_bytes: int | None = None
    if not isinstance(blob_entry, Mapping):
        errors.append(f"missing {RANS_V1_TENSOR_NAME} tensor header for rans_v1")
    else:
        if blob_entry.get("dtype") != "U8":
            errors.append(f"{RANS_V1_TENSOR_NAME} dtype must be U8 for rans_v1")
        shape = _parse_shape(blob_entry.get("shape"))
        if shape is None or len(shape) != 1 or shape[0] < 1 or shape[0] > MAX_RANS_BLOB_BYTES:
            errors.append(
                f"{RANS_V1_TENSOR_NAME} shape must be 1D [1..{MAX_RANS_BLOB_BYTES}] for rans_v1"
            )
        else:
            blob_bytes = shape[0]
        offsets = _parse_data_offsets(blob_entry.get("data_offsets"))
        if offsets is None:
            errors.append(f"{RANS_V1_TENSOR_NAME} has invalid data_offsets for rans_v1")
        else:
            start, end = offsets
            span = end - start
            if blob_bytes is not None and span != blob_bytes:
                errors.append(
                    f"{RANS_V1_TENSOR_NAME} data_offsets span ({span}) != shape ({blob_bytes})"
                )
            if span > MAX_RANS_BLOB_BYTES:
                errors.append(
                    f"{RANS_V1_TENSOR_NAME} exceeds {MAX_RANS_BLOB_BYTES} byte cap"
                )
            if header_len is not None and file_size is not None and 8 + header_len + end > file_size:
                errors.append(f"{RANS_V1_TENSOR_NAME} data_offsets exceed file size")

    raw_bytes = _parse_positive_int_meta(meta_raw.get("orrery_cplm_lex_rans_raw_bytes"))
    if raw_bytes is None or raw_bytes > MAX_RANS_BLOB_BYTES:
        errors.append(
            f"invalid orrery_cplm_lex_rans_raw_bytes (expected integer 1..{MAX_RANS_BLOB_BYTES})"
        )

    payload_sha = meta_raw.get("orrery_cplm_lex_rans_payload_sha256")
    if not _is_sha256_hex(payload_sha):
        errors.append(
            "invalid orrery_cplm_lex_rans_payload_sha256 (expected 64-char hex SHA-256)"
        )

    receipt_valid = False
    for sha_key in _OPTIONAL_RANS_SHA256_KEYS:
        if sha_key in meta_raw:
            sha_val = meta_raw.get(sha_key)
            if not _is_sha256_hex(sha_val):
                errors.append(
                    f"invalid {sha_key} (expected 64-char hex SHA-256)"
                )
            elif sha_key == "orrery_cplm_lex_receipt_sha256":
                receipt_valid = True

    unexpected_lex = sorted(
        key
        for key in header
        if isinstance(key, str)
        and key != RANS_V1_TENSOR_NAME
        and (
            key.startswith("lex_")
            or key.startswith("cplm_head.lex_")
            or key in _FORBIDDEN_RANS_MORPH_TENSORS
        )
    )
    if unexpected_lex:
        errors.append(
            f"unexpected lexical/packed-stem tensor(s) in rans_v1 sidecar: {', '.join(unexpected_lex[:4])}"
        )

    rans_magic_ok: bool | None = None
    if rans_prefix is not None:
        rans_magic_ok = len(rans_prefix) >= len(RANS_V1_MAGIC) and rans_prefix[: len(RANS_V1_MAGIC)] == RANS_V1_MAGIC
        if not rans_magic_ok:
            errors.append(f"{RANS_V1_TENSOR_NAME} magic mismatch (expected OCSR14 v1 header)")
        elif len(rans_prefix) < RANS_V1_HEADER_BYTES:
            rans_magic_ok = False
            errors.append(
                f"{RANS_V1_TENSOR_NAME} header truncated "
                f"(expected {RANS_V1_HEADER_BYTES} byte OCSR14 header, got {len(rans_prefix)})"
            )
        else:
            (
                _magic,
                raw_flags,
                bi_rows,
                bi_nnz,
                skip_rows,
                skip_nnz,
                uni_rows,
                uni_nnz,
                stems,
                members,
                tok_sha_bytes,
                pay_sha_bytes,
            ) = _OCSR14_HEADER_STRUCT.unpack_from(rans_prefix)
            mode = raw_flags & 0xFF
            upper_flags = raw_flags >> 8
            if mode != RANS_V1_MODE_ANS or upper_flags != 0:
                errors.append(
                    f"{RANS_V1_TENSOR_NAME} unsupported OCSR14 mode/flags (expected mode={RANS_V1_MODE_ANS}, flags=0)"
                )
            else:
                header_raw_bytes = (
                    2 * (stems + 1 + members + RANS_V1_VOCAB_SIZE)
                    + 8 * (RANS_V1_VOCAB_SIZE + 1)
                    + (6 * bi_rows + 4 * bi_nnz + 4)
                    + (6 * skip_rows + 4 * skip_nnz + 4)
                    + (6 * uni_rows + 4 * uni_nnz + 4)
                )
                if raw_bytes is not None and header_raw_bytes != raw_bytes:
                    errors.append(
                        f"orrery_cplm_lex_rans_raw_bytes ({raw_bytes}) mismatches "
                        f"OCSR14 header raw size ({header_raw_bytes})"
                    )
                if _is_sha256_hex(payload_sha) and isinstance(payload_sha, str):
                    if pay_sha_bytes.hex() != payload_sha.lower():
                        errors.append(
                            "orrery_cplm_lex_rans_payload_sha256 mismatches OCSR14 header digest"
                        )
                tok_sha_meta = meta_raw.get("orrery_cplm_lex_rans_tokenizer_sha256")
                if _is_sha256_hex(tok_sha_meta) and isinstance(tok_sha_meta, str):
                    if tok_sha_bytes.hex() != tok_sha_meta.lower():
                        errors.append(
                            "orrery_cplm_lex_rans_tokenizer_sha256 mismatches OCSR14 header digest"
                        )
    elif file_size is not None and not errors:
        rans_magic_ok = False
        errors.append(f"{RANS_V1_TENSOR_NAME} magic header unreadable or truncated")

    return errors, {
        "rans_blob_bytes": blob_bytes,
        "rans_raw_bytes": raw_bytes,
        "rans_magic_ok": rans_magic_ok,
        "has_receipt_sha256": receipt_valid,
    }


_FP32_MAX = 3.4028234e38
_FP32_MIN_STD = 1e-12
_CANONICAL_RICHGATE_6F_FEATURES = (
    "intercept",
    "base_novel_entropy",
    "log1p_lex_max_prob",
    "has_bigram_hit",
    "has_skip_hit",
    "pointer_seen_mass",
)
_CANONICAL_RICHGATE_10F_FEATURES = (
    "intercept",
    "base_novel_entropy",
    "log1p_lex_max_prob",
    "has_bigram_hit",
    "has_skip_hit",
    "pointer_seen_mass",
    "log1p_bigram_mass",
    "log1p_skip_mass",
    "bigram_skip_agreement",
    "base_top1_prob",
)
_CANONICAL_RICHGATE_12F_DECL_FEATURES = (
    *_CANONICAL_RICHGATE_10F_FEATURES,
    "decl_cue_hit",
    "decl_top_prob",
)
_RICHGATE_12F_DECL_SCHEMA = "contextual_richgate_12f_decl_v1"
_CPLM_LEX_ACTIVATION_SCHEMA = "orrery_cplm_lex_activation_v1"
_RICHGATE_12F_DECL_PARAM_BYTES = 160
_RICHGATE_12F_DECL_FLOAT_COUNT = 40  # 10 l6 + 9 mean + 9 std + 12 residual
_RICHGATE_12F_DECL_B64_LEN = 216  # base64(160 bytes)
_RICHGATE_12F_DECL_RING_KEYS = frozenset({
    "max_entries",
    "max_chain",
    "file_sep_id",
    "clear_ids",
    "keywords",
})
_RICHGATE_12F_DECL_RING_MAX_ENTRIES = 64
_RICHGATE_12F_DECL_RING_MAX_CHAIN = 12
_RICHGATE_12F_DECL_RING_FILE_SEP_ID = 15
_TREE2_LAZY_PREGATE_SCHEMA = "cplm_tree2_lazy_pregate_v1"
_RICHGATE_VARIANTS: tuple[tuple[str, str, str, int, int], ...] = (
    ("contextual_richgate_6f", "contextual_richgate_6f_v1", "richgate_sha256", 6, 5),
    ("contextual_richgate_10f_noc3", "contextual_richgate_10f_noc3_v1", "richgate_10f_noc3_sha256", 10, 9),
    ("contextual_richgate_12f_decl", _RICHGATE_12F_DECL_SCHEMA, "richgate_12f_decl_sha256", 12, 9),
)
_MAX_RICHGATE_JSON_BYTES = 16 * 1024


def _as_finite_float(val: object, *, max_abs: float | None = None) -> float | None:
    """Convert ``int | float`` (never ``bool``) to a finite Python float safely."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if isinstance(val, int) and val.bit_length() > 1024:
        return None
    try:
        fval = float(val)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(fval):
        return None
    if max_abs is not None and abs(fval) > max_abs:
        return None
    return fval


def _pack_f32(val: object) -> float | None:
    """Validate and round-trip one finite IEEE-754 float32 value without overflowing."""
    fval = _as_finite_float(val, max_abs=_FP32_MAX)
    if fval is None:
        return None
    try:
        f32: float = struct.unpack("<f", struct.pack("<f", fval))[0]
    except (OverflowError, struct.error):
        return None
    return f32 if math.isfinite(f32) else None


def _is_valid_fp32_value(val: object, *, min_value: float | None = None) -> bool:
    f32 = _pack_f32(val)
    if f32 is None:
        return False
    if min_value is not None and f32 <= min_value:
        return False
    return True


def _is_valid_sha256_hex(digest: object) -> bool:
    return (
        isinstance(digest, str)
        and len(digest) == 64
        and all(ch in "0123456789abcdefABCDEF" for ch in digest)
    )


_TREE2_DRAFT_GATE_SCHEMA = "cplm_tree2_draft_gate_2x16_v1"
_TREE2_DRAFT_GATE_PARAM_BYTES = 128
_TREE2_DRAFT_GATE_WEIGHTS_LEN = 32  # 2x16 float32 weights == 128 bytes
_TREE2_EXPERT_ORDER = ["pointer", "lexical"]


_TREE2_FEATURE_NAMES: tuple[str, ...] = (
    "bias",
    "length/32",
    "distinct_successors/32",
    "ind_hit",
    "ind_fraction",
    "ptr_top",
    "ptr_next",
    "lex_hit",
    "lex_top",
    "lex_next",
    "bi_hit",
    "skip_hit",
    "log1p_bi",
    "log1p_skip_half",
    "log(.001+ptr_top)",
    "log(.001+lex_top)",
)


def _extract_tree2_flat_weights(gate_obj: Mapping[object, object]) -> tuple[list[float] | None, list[str]]:
    """Extract canonical 32 float32 weights from ``weights_f32`` (2x16), ``weights`` (2x16 or 32), or payload."""
    errs: list[str] = []
    flat_from_nested: list[float] | None = None
    if "weights_f32" in gate_obj and gate_obj["weights_f32"] is not None:
        raw_nested = gate_obj["weights_f32"]
        if (
            not isinstance(raw_nested, list)
            or len(raw_nested) != 2
            or not all(
                isinstance(row, list) and len(row) == 16 and all(_is_valid_fp32_value(v) for v in row)
                for row in raw_nested
            )
        ):
            errs.append("tree2_draft_gate weights_f32 must be 2x16 finite float32 rows")
        else:
            packed_nested = [_pack_f32(v) for row in raw_nested for v in row]
            if any(p is None for p in packed_nested):
                errs.append("tree2_draft_gate weights_f32 must be 2x16 finite float32 rows")
            else:
                flat_from_nested = [p for p in packed_nested if p is not None]
    flat_from_list: list[float] | None = None
    if "weights" in gate_obj and gate_obj["weights"] is not None:
        raw_flat = gate_obj["weights"]
        if (
            isinstance(raw_flat, list)
            and len(raw_flat) == 2
            and all(
                isinstance(row, list) and len(row) == 16 and all(_is_valid_fp32_value(v) for v in row)
                for row in raw_flat
            )
        ):
            packed_list_2d = [_pack_f32(v) for row in raw_flat for v in row]
            if any(p is None for p in packed_list_2d):
                errs.append(
                    f"tree2_draft_gate weights must contain exactly {_TREE2_DRAFT_GATE_WEIGHTS_LEN} finite float32 values (or 2x16 rows)"
                )
            else:
                flat_from_list = [p for p in packed_list_2d if p is not None]
        elif (
            not isinstance(raw_flat, list)
            or len(raw_flat) != _TREE2_DRAFT_GATE_WEIGHTS_LEN
            or not all(_is_valid_fp32_value(v) for v in raw_flat)
        ):
            errs.append(
                f"tree2_draft_gate weights must contain exactly {_TREE2_DRAFT_GATE_WEIGHTS_LEN} finite float32 values (or 2x16 rows)"
            )
        else:
            packed_list = [_pack_f32(v) for v in raw_flat]
            if any(p is None for p in packed_list):
                errs.append(
                    f"tree2_draft_gate weights must contain exactly {_TREE2_DRAFT_GATE_WEIGHTS_LEN} finite float32 values (or 2x16 rows)"
                )
            else:
                flat_from_list = [p for p in packed_list if p is not None]
    if flat_from_nested is not None and flat_from_list is not None:
        if flat_from_nested != flat_from_list:
            errs.append("tree2_draft_gate weights and weights_f32 do not match")
    return flat_from_nested if flat_from_nested is not None else flat_from_list, errs


def _is_lower_sha256_hex(digest: object) -> bool:
    return (
        isinstance(digest, str)
        and len(digest) == 64
        and digest.isascii()
        and _HEX_LOWER.issuperset(digest)
    )


def _canonical_json_sha256(obj: object) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


_TREE2_BUDGET_CONTROLLER_SCHEMA = "cplm_tree2_budget_controller_v1"
_TREE2_BUDGET_CONTROLLER_PARAM_BYTES = 96
_TREE2_BUDGET_CONTROLLER_WEIGHTS_LEN = 24  # 24 float32 weights == 96 bytes
_TREE2_BUDGET_B64_LEN = 128  # base64(96 bytes)
_TREE2_DRAFT_GATE_B64_LEN = 172  # base64(128 bytes)
_TREE2_BUDGET_PRICE_KEYS = ("B1", "B2", "B3", "B4")
_TREE2_ALLOWED_TARGET_SCHEMAS = frozenset({
    "contextual_richgate_6f_v1",
    "contextual_richgate_10f_noc3_v1",
    "contextual_richgate_12f_decl_v1",
})


def _validate_budget_price_profile(ctrl_obj: Mapping[object, object]) -> str | None:
    has_pp = "price_profile" in ctrl_obj
    has_pr = "prices" in ctrl_obj
    if not has_pp and not has_pr:
        return "tree2_budget_controller requires positive B1..B4 price_profile or prices"
    if has_pp and has_pr:
        return "tree2_budget_controller must specify only one of price_profile or prices"
    raw_prices = ctrl_obj["price_profile"] if has_pp else ctrl_obj["prices"]
    if isinstance(raw_prices, list):
        if len(raw_prices) != 4:
            return "tree2_budget_controller price profile array must have length 4"
        for item in raw_prices:
            fval = _as_finite_float(item)
            if fval is None or fval <= 0.0:
                return "tree2_budget_controller price profile values must be strictly positive finite numbers"
        return None
    if isinstance(raw_prices, Mapping):
        for key in _TREE2_BUDGET_PRICE_KEYS:
            fval = _as_finite_float(raw_prices.get(key))
            if fval is None or fval <= 0.0:
                return f"tree2_budget_controller price profile missing positive '{key}'"
        return None
    return "tree2_budget_controller price_profile must be an object or 4-element array"


def _validate_tree2_budget_controller(ctrl_obj: object) -> list[str]:
    """Validate optional ``cplm_tree2_budget_controller`` / ``tree2_budget_controller`` (96 B ``<24f``)."""
    if ctrl_obj is None:
        return []
    if not isinstance(ctrl_obj, Mapping):
        return ["tree2_budget_controller must be a JSON object or null"]
    errs: list[str] = []
    has_sv = "schema_version" in ctrl_obj and ctrl_obj["schema_version"] is not None
    has_sc = "schema" in ctrl_obj and ctrl_obj["schema"] is not None
    if has_sv and has_sc and ctrl_obj["schema_version"] != ctrl_obj["schema"]:
        errs.append("tree2_budget_controller 'schema_version' and 'schema' disagree")
    schema_val = ctrl_obj["schema_version"] if has_sv else ctrl_obj.get("schema")
    if schema_val != _TREE2_BUDGET_CONTROLLER_SCHEMA:
        errs.append(
            f"unsupported tree2_budget_controller schema_version (expected {_TREE2_BUDGET_CONTROLLER_SCHEMA})"
        )
    pb = ctrl_obj.get("param_bytes")
    if type(pb) is not int or pb != _TREE2_BUDGET_CONTROLLER_PARAM_BYTES:
        errs.append(
            f"tree2_budget_controller param_bytes must be integer {_TREE2_BUDGET_CONTROLLER_PARAM_BYTES}"
        )
    flat_weights: list[float] | None = None
    has_wf32 = "weights_f32" in ctrl_obj and ctrl_obj["weights_f32"] is not None
    has_w = "weights" in ctrl_obj and ctrl_obj["weights"] is not None
    raw_w: object = ctrl_obj["weights_f32"] if has_wf32 else (ctrl_obj["weights"] if has_w else None)
    if raw_w is not None:
        if (
            isinstance(raw_w, list)
            and len(raw_w) == 2
            and all(
                isinstance(row, list) and len(row) == 12 and all(_is_valid_fp32_value(v) for v in row)
                for row in raw_w
            )
        ):
            packed_2d = [_pack_f32(v) for row in raw_w for v in row]
            if any(p is None for p in packed_2d):
                errs.append(
                    f"tree2_budget_controller weights_f32 must contain exactly {_TREE2_BUDGET_CONTROLLER_WEIGHTS_LEN} finite float32 values (or 2x12 rows)"
                )
            else:
                flat_weights = [p for p in packed_2d if p is not None]
        elif (
            not isinstance(raw_w, list)
            or len(raw_w) != _TREE2_BUDGET_CONTROLLER_WEIGHTS_LEN
            or not all(_is_valid_fp32_value(v) for v in raw_w)
        ):
            errs.append(
                f"tree2_budget_controller weights_f32 must contain exactly {_TREE2_BUDGET_CONTROLLER_WEIGHTS_LEN} finite float32 values (or 2x12 rows)"
            )
        else:
            packed_1d = [_pack_f32(v) for v in raw_w]
            if any(p is None for p in packed_1d):
                errs.append(
                    f"tree2_budget_controller weights_f32 must contain exactly {_TREE2_BUDGET_CONTROLLER_WEIGHTS_LEN} finite float32 values (or 2x12 rows)"
                )
            else:
                flat_weights = [p for p in packed_1d if p is not None]
    has_b64 = "payload_b64" in ctrl_obj and ctrl_obj["payload_b64"] is not None
    has_psha = "payload_sha256" in ctrl_obj and ctrl_obj["payload_sha256"] is not None
    if has_psha and not _is_lower_sha256_hex(ctrl_obj["payload_sha256"]):
        errs.append("tree2_budget_controller.payload_sha256 must be a lowercase 64-hex SHA-256 string")
    if has_psha and not has_b64:
        errs.append("tree2_budget_controller.payload_sha256 requires payload_b64")
    if has_b64 and not has_psha:
        errs.append("tree2_budget_controller.payload_b64 requires lowercase payload_sha256")
    if has_b64 and flat_weights is None:
        errs.append("tree2_budget_controller.payload_b64 requires weights_f32 mirror")
    if has_b64:
        raw_b64 = ctrl_obj["payload_b64"]
        if not isinstance(raw_b64, str) or len(raw_b64) != _TREE2_BUDGET_B64_LEN:
            errs.append(
                f"tree2_budget_controller.payload_b64 must be a canonical {_TREE2_BUDGET_B64_LEN}-char base64 string"
            )
        else:
            try:
                decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError):
                errs.append("tree2_budget_controller.payload_b64 is not valid base64")
            else:
                if base64.b64encode(decoded).decode("ascii") != raw_b64:
                    errs.append("tree2_budget_controller.payload_b64 must be canonical base64")
                if len(decoded) != _TREE2_BUDGET_CONTROLLER_PARAM_BYTES:
                    errs.append(
                        f"tree2_budget_controller.payload_b64 must decode to exactly {_TREE2_BUDGET_CONTROLLER_PARAM_BYTES} bytes"
                    )
                else:
                    if has_psha and _is_lower_sha256_hex(ctrl_obj["payload_sha256"]):
                        if hashlib.sha256(decoded).hexdigest() != ctrl_obj["payload_sha256"]:
                            errs.append("tree2_budget_controller.payload_sha256 mismatches decoded payload_b64")
                    unpacked = list(struct.unpack("<24f", decoded))
                    if not all(math.isfinite(v) for v in unpacked):
                        errs.append("tree2_budget_controller.payload_b64 contains non-finite float32 values")
                    elif flat_weights is not None and unpacked != flat_weights:
                        errs.append("tree2_budget_controller.payload_b64 float32 values mismatch weights_f32")
    if flat_weights is None and not has_b64:
        errs.append("tree2_budget_controller requires payload_b64 + payload_sha256 + weights_f32 mirror")
    price_err = _validate_budget_price_profile(ctrl_obj)
    if price_err is not None:
        errs.append(price_err)
    if "dynamic_greedy" in ctrl_obj and type(ctrl_obj["dynamic_greedy"]) is not bool:
        errs.append("tree2_budget_controller 'dynamic_greedy' must be boolean")
    return errs


def _validate_tree2_draft_gate(gate_obj: object) -> list[str]:
    """Validate optional ``tree2_draft_gate`` receipt object."""
    if gate_obj is None:
        return []
    if not isinstance(gate_obj, Mapping):
        return ["tree2_draft_gate must be a JSON object or null"]
    errs: list[str] = []
    if gate_obj.get("schema_version") != _TREE2_DRAFT_GATE_SCHEMA:
        errs.append(
            f"unsupported tree2_draft_gate schema_version (expected {_TREE2_DRAFT_GATE_SCHEMA})"
        )
    pb = gate_obj.get("param_bytes")
    if type(pb) is not int or pb != _TREE2_DRAFT_GATE_PARAM_BYTES:
        errs.append(f"tree2_draft_gate param_bytes must be integer {_TREE2_DRAFT_GATE_PARAM_BYTES}")
    if gate_obj.get("expert_order") != _TREE2_EXPERT_ORDER:
        errs.append('tree2_draft_gate expert_order must be ["pointer", "lexical"]')
    fnames = gate_obj.get("feature_names")
    if not isinstance(fnames, list) or tuple(fnames) != _TREE2_FEATURE_NAMES:
        errs.append("tree2_draft_gate feature_names must match canonical 16-feature order")
    if "target_schema" in gate_obj and gate_obj["target_schema"] is not None:
        target_schema = gate_obj["target_schema"]
        if not isinstance(target_schema, str) or target_schema not in _TREE2_ALLOWED_TARGET_SCHEMAS:
            errs.append("tree2_draft_gate target_schema is unknown or invalid")
    flat_weights, weight_errs = _extract_tree2_flat_weights(gate_obj)
    errs.extend(weight_errs)
    if "tree2_draft_sha256" in gate_obj and gate_obj["tree2_draft_sha256"] is not None:
        if not _is_lower_sha256_hex(gate_obj["tree2_draft_sha256"]):
            errs.append("tree2_draft_gate.tree2_draft_sha256 must be a lowercase 64-hex SHA-256 string")

    has_b64 = "payload_b64" in gate_obj and gate_obj["payload_b64"] is not None
    has_psha = "payload_sha256" in gate_obj and gate_obj["payload_sha256"] is not None
    if has_psha and not _is_lower_sha256_hex(gate_obj["payload_sha256"]):
        errs.append("tree2_draft_gate.payload_sha256 must be a lowercase 64-hex SHA-256 string")
    if has_psha and not has_b64:
        errs.append("tree2_draft_gate.payload_sha256 requires payload_b64")
    if has_b64 and not has_psha:
        errs.append("tree2_draft_gate.payload_b64 requires lowercase payload_sha256")
    if has_b64 and flat_weights is None and not weight_errs:
        errs.append("tree2_draft_gate.payload_b64 requires weights_f32 or weights mirror")
    payload_weights: list[float] | None = None
    if has_b64:
        raw_b64 = gate_obj["payload_b64"]
        if not isinstance(raw_b64, str) or len(raw_b64) != _TREE2_DRAFT_GATE_B64_LEN:
            errs.append(
                f"tree2_draft_gate.payload_b64 must be a canonical {_TREE2_DRAFT_GATE_B64_LEN}-char base64 string"
            )
        else:
            try:
                decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError):
                errs.append("tree2_draft_gate.payload_b64 is not valid base64")
            else:
                if base64.b64encode(decoded).decode("ascii") != raw_b64:
                    errs.append("tree2_draft_gate.payload_b64 must be canonical base64")
                if len(decoded) != _TREE2_DRAFT_GATE_PARAM_BYTES:
                    errs.append(
                        f"tree2_draft_gate.payload_b64 must decode to exactly {_TREE2_DRAFT_GATE_PARAM_BYTES} bytes"
                    )
                else:
                    if has_psha and _is_lower_sha256_hex(gate_obj["payload_sha256"]):
                        if hashlib.sha256(decoded).hexdigest() != gate_obj["payload_sha256"]:
                            errs.append("tree2_draft_gate.payload_sha256 mismatches decoded payload_b64")
                    unpacked = list(struct.unpack("<32f", decoded))
                    if not all(math.isfinite(v) for v in unpacked):
                        errs.append("tree2_draft_gate.payload_b64 contains non-finite float32 values")
                    else:
                        payload_weights = unpacked
                        if flat_weights is not None and unpacked != flat_weights:
                            errs.append("tree2_draft_gate.payload_b64 float32 values mismatch weights")
    if flat_weights is None and payload_weights is None and not weight_errs:
        errs.append("tree2_draft_gate requires weights_f32 (2x16) or weights (32 or 2x16) mirror")
    return errs


_TREE2_LAZY_PREGATE_PARAM_BYTES = 1056  # 2 x 66 x 2 float32 == 264 floats
_TREE2_LAZY_PREGATE_FLOAT_COUNT = 264
_TREE2_LAZY_PREGATE_SLOTS = 66
_TREE2_LAZY_PREGATE_MODES = ("greedy", "T0.8")
_TREE2_LAZY_PREGATE_B64_LEN = 1408  # base64(1056 bytes)


def _validate_tree2_lazy_pregate(pregate_obj: object) -> list[str]:
    """Validate optional ``tree2_lazy_pregate`` (``cplm_tree2_lazy_pregate_v1``, 1,056 B ``<264f``)."""
    if pregate_obj is None:
        return []
    if not isinstance(pregate_obj, Mapping):
        return ["tree2_lazy_pregate must be a JSON object or null"]
    errs: list[str] = []
    has_sv = "schema_version" in pregate_obj and pregate_obj["schema_version"] is not None
    has_sc = "schema" in pregate_obj and pregate_obj["schema"] is not None
    if has_sv and has_sc and pregate_obj["schema_version"] != pregate_obj["schema"]:
        errs.append("tree2_lazy_pregate 'schema_version' and 'schema' disagree")
    schema_val = pregate_obj["schema_version"] if has_sv else pregate_obj.get("schema")
    if schema_val != _TREE2_LAZY_PREGATE_SCHEMA:
        errs.append(
            f"unsupported tree2_lazy_pregate schema_version (expected {_TREE2_LAZY_PREGATE_SCHEMA})"
        )
    pb = pregate_obj.get("param_bytes")
    if type(pb) is not int or pb != _TREE2_LAZY_PREGATE_PARAM_BYTES:
        errs.append(
            f"tree2_lazy_pregate param_bytes must be integer {_TREE2_LAZY_PREGATE_PARAM_BYTES}"
        )
    slots = pregate_obj.get("slots")
    if type(slots) is not int or slots != _TREE2_LAZY_PREGATE_SLOTS:
        errs.append(f"tree2_lazy_pregate slots must be integer {_TREE2_LAZY_PREGATE_SLOTS}")
    modes = pregate_obj.get("modes")
    if not isinstance(modes, list) or tuple(modes) != _TREE2_LAZY_PREGATE_MODES:
        errs.append(f"tree2_lazy_pregate modes must be {list(_TREE2_LAZY_PREGATE_MODES)!r}")
    if "tree2_lazy_pregate_sha256" in pregate_obj and pregate_obj["tree2_lazy_pregate_sha256"] is not None:
        if not _is_lower_sha256_hex(pregate_obj["tree2_lazy_pregate_sha256"]):
            errs.append("tree2_lazy_pregate.tree2_lazy_pregate_sha256 must be a lowercase 64-hex SHA-256 string")

    raw_b64 = pregate_obj.get("payload_b64")
    raw_psha = pregate_obj.get("payload_sha256")
    psha_ok = _is_lower_sha256_hex(raw_psha)
    if not psha_ok:
        errs.append("tree2_lazy_pregate.payload_sha256 must be a lowercase 64-hex SHA-256 string")
    if not isinstance(raw_b64, str) or len(raw_b64) != _TREE2_LAZY_PREGATE_B64_LEN:
        errs.append(
            f"tree2_lazy_pregate.payload_b64 must be a canonical {_TREE2_LAZY_PREGATE_B64_LEN}-char base64 string"
        )
    else:
        try:
            decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            errs.append("tree2_lazy_pregate.payload_b64 is not valid base64")
        else:
            if base64.b64encode(decoded).decode("ascii") != raw_b64:
                errs.append("tree2_lazy_pregate.payload_b64 must be canonical base64")
            if len(decoded) != _TREE2_LAZY_PREGATE_PARAM_BYTES:
                errs.append(
                    f"tree2_lazy_pregate.payload_b64 must decode to exactly {_TREE2_LAZY_PREGATE_PARAM_BYTES} bytes"
                )
            else:
                if psha_ok and hashlib.sha256(decoded).hexdigest() != raw_psha:
                    errs.append("tree2_lazy_pregate.payload_sha256 mismatches decoded payload_b64")
                unpacked = struct.unpack(f"<{_TREE2_LAZY_PREGATE_FLOAT_COUNT}f", decoded)
                if not all(math.isfinite(v) for v in unpacked):
                    errs.append("tree2_lazy_pregate.payload_b64 contains non-finite float32 values")
                else:
                    for idx in range(0, _TREE2_LAZY_PREGATE_FLOAT_COUNT, 2):
                        primary, joint = unpacked[idx], unpacked[idx + 1]
                        if joint < 0.0 or primary > 1.0 or joint > primary:
                            errs.append(
                                "tree2_lazy_pregate violates monotone survival bounds 0 <= joint <= primary <= 1"
                            )
                            break
    return errs


def _validate_richgate_12f_decl_ring_config(ring_obj: object) -> list[str]:
    """Validate exact 5-key ``ring_config`` for ``contextual_richgate_12f_decl_v1``."""
    if not isinstance(ring_obj, Mapping):
        return ["richgate_12f_decl ring_config must be a JSON object"]
    errs: list[str] = []
    keys = set(ring_obj.keys())
    if keys != _RICHGATE_12F_DECL_RING_KEYS:
        errs.append(
            "richgate_12f_decl ring_config must contain exact keys: "
            + ", ".join(sorted(_RICHGATE_12F_DECL_RING_KEYS))
        )
    max_entries = ring_obj.get("max_entries")
    if type(max_entries) is not int or max_entries != _RICHGATE_12F_DECL_RING_MAX_ENTRIES:
        errs.append(
            f"richgate_12f_decl ring_config.max_entries must be integer {_RICHGATE_12F_DECL_RING_MAX_ENTRIES}"
        )
    max_chain = ring_obj.get("max_chain")
    if type(max_chain) is not int or max_chain != _RICHGATE_12F_DECL_RING_MAX_CHAIN:
        errs.append(
            f"richgate_12f_decl ring_config.max_chain must be integer {_RICHGATE_12F_DECL_RING_MAX_CHAIN}"
        )
    file_sep_id = ring_obj.get("file_sep_id")
    if type(file_sep_id) is not int or file_sep_id != _RICHGATE_12F_DECL_RING_FILE_SEP_ID:
        errs.append(
            f"richgate_12f_decl ring_config.file_sep_id must be integer {_RICHGATE_12F_DECL_RING_FILE_SEP_ID}"
        )
    clear_ids = ring_obj.get("clear_ids")
    if (
        not isinstance(clear_ids, list)
        or not (1 <= len(clear_ids) <= _RICHGATE_12F_DECL_RING_MAX_ENTRIES)
        or not all(type(item) is int and item >= 0 for item in clear_ids)
    ):
        errs.append("richgate_12f_decl ring_config.clear_ids must be a non-empty bounded list of non-negative ints")
    keywords = ring_obj.get("keywords")
    if (
        not isinstance(keywords, list)
        or not (1 <= len(keywords) <= _RICHGATE_12F_DECL_RING_MAX_ENTRIES)
        or not all(isinstance(item, str) and bool(item.strip()) for item in keywords)
    ):
        errs.append("richgate_12f_decl ring_config.keywords must be a non-empty bounded list of non-empty strings")
    return errs


def _to_fp32_list(raw: object, expected_len: int, *, min_value: float | None = None) -> list[float] | None:
    if not isinstance(raw, list) or len(raw) != expected_len:
        return None
    out: list[float] = []
    for item in raw:
        f32 = _pack_f32(item)
        if f32 is None or (min_value is not None and f32 <= min_value):
            return None
        out.append(f32)
    return out


def _validate_richgate_12f_decl(gate_obj: Mapping[object, object]) -> list[str]:
    """Validate Orrery's exact ``contextual_richgate_12f_decl_v1`` 160-byte residual schema."""
    errs: list[str] = []
    if "weights" in gate_obj and gate_obj["weights"] is not None:
        errs.append("richgate_12f_decl must use l6_weights[10] and residual_weights[12], not legacy weights")

    pb = gate_obj.get("param_bytes")
    if type(pb) is not int or pb != _RICHGATE_12F_DECL_PARAM_BYTES:
        errs.append(f"richgate_12f_decl param_bytes must be integer {_RICHGATE_12F_DECL_PARAM_BYTES}")

    fnames = gate_obj.get("feature_names")
    if not isinstance(fnames, list) or tuple(fnames) != _CANONICAL_RICHGATE_12F_DECL_FEATURES:
        errs.append("richgate_12f_decl feature_names must match canonical 12f_decl order ending in decl_cue_hit, decl_top_prob")

    l6_f32 = _to_fp32_list(gate_obj.get("l6_weights"), 10)
    if l6_f32 is None:
        errs.append("richgate_12f_decl l6_weights must contain exactly 10 finite float32 values")

    mean_f32 = _to_fp32_list(gate_obj.get("feature_mean"), 9)
    if mean_f32 is None:
        errs.append("richgate_12f_decl feature_mean must contain exactly 9 finite float32 values")

    std_f32 = _to_fp32_list(gate_obj.get("feature_std"), 9, min_value=_FP32_MIN_STD)
    if std_f32 is None:
        errs.append("richgate_12f_decl feature_std must contain exactly 9 finite float32 values > 1e-12")

    res_f32 = _to_fp32_list(gate_obj.get("residual_weights"), 12)
    if res_f32 is None:
        errs.append("richgate_12f_decl residual_weights must contain exactly 12 finite float32 values")

    raw_b64 = gate_obj.get("payload_b64")
    raw_psha = gate_obj.get("payload_sha256")
    psha_ok = _is_lower_sha256_hex(raw_psha)
    if not psha_ok:
        errs.append("richgate_12f_decl payload_sha256 must be a lowercase 64-hex SHA-256 string")
    if not isinstance(raw_b64, str) or len(raw_b64) != _RICHGATE_12F_DECL_B64_LEN:
        errs.append(
            f"richgate_12f_decl payload_b64 must be a canonical {_RICHGATE_12F_DECL_B64_LEN}-char base64 string"
        )
    else:
        try:
            decoded = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            errs.append("richgate_12f_decl payload_b64 is not valid base64")
        else:
            if base64.b64encode(decoded).decode("ascii") != raw_b64:
                errs.append("richgate_12f_decl payload_b64 must be canonical base64")
            if len(decoded) != _RICHGATE_12F_DECL_PARAM_BYTES:
                errs.append(
                    f"richgate_12f_decl payload_b64 must decode to exactly {_RICHGATE_12F_DECL_PARAM_BYTES} bytes"
                )
            else:
                if psha_ok and hashlib.sha256(decoded).hexdigest() != raw_psha:
                    errs.append("richgate_12f_decl payload_sha256 mismatches decoded payload_b64")
                unpacked = list(struct.unpack(f"<{_RICHGATE_12F_DECL_FLOAT_COUNT}f", decoded))
                if not all(math.isfinite(v) for v in unpacked):
                    errs.append("richgate_12f_decl payload_b64 contains non-finite float32 values")
                elif l6_f32 is not None and mean_f32 is not None and std_f32 is not None and res_f32 is not None:
                    expected = [*l6_f32, *mean_f32, *std_f32, *res_f32]
                    if unpacked != expected:
                        errs.append("richgate_12f_decl payload_b64 float32 values mismatch mirrored arrays")

    errs.extend(_validate_richgate_12f_decl_ring_config(gate_obj.get("ring_config")))
    return errs


def _validate_richgate_receipt_json(raw_json: object) -> tuple[str, list[str]]:
    """Validate optional ``orrery_cplm_lex_receipt_json`` metadata entry.

    Returns ``(status, errors)`` where ``status`` is one of
    ``"inactive"``, ``"valid"``, or ``"invalid"``.
    """
    if raw_json is None:
        return "inactive", []
    if not isinstance(raw_json, str) or not raw_json.strip():
        return "invalid", ["orrery_cplm_lex_receipt_json must be a non-empty JSON string"]
    if len(raw_json.encode("utf-8")) > _MAX_RICHGATE_JSON_BYTES:
        return "invalid", ["orrery_cplm_lex_receipt_json exceeds 16 KiB bound"]
    dup_found = False

    def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal dup_found
        out = dict(pairs)
        if len(out) != len(pairs):
            dup_found = True
        return out

    def _reject_const(token: str) -> None:
        raise ValueError(f"non-finite JSON constant: {token}")

    try:
        parsed = json.loads(
            raw_json,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_const,
        )
    except (ValueError, RecursionError):
        return "invalid", ["orrery_cplm_lex_receipt_json is not valid strict JSON"]
    if dup_found:
        return "invalid", ["orrery_cplm_lex_receipt_json must not contain duplicate keys"]
    # Treat literal JSON "null" identically to absent/None (SI legacy compatible).
    if parsed is None:
        return "inactive", []
    if not isinstance(parsed, Mapping):
        return "invalid", ["orrery_cplm_lex_receipt_json must be a JSON object or null"]

    has_top_digest = "richgate_sha256" in parsed and parsed["richgate_sha256"] is not None
    if has_top_digest and not _is_valid_sha256_hex(parsed["richgate_sha256"]):
        return "invalid", ["richgate_sha256 must be a 64-hex SHA-256 string"]

    has_top_10f_digest = "richgate_10f_noc3_sha256" in parsed and parsed["richgate_10f_noc3_sha256"] is not None
    if has_top_10f_digest and not _is_valid_sha256_hex(parsed["richgate_10f_noc3_sha256"]):
        return "invalid", ["richgate_10f_noc3_sha256 must be a 64-hex SHA-256 string"]

    has_top_12f_digest = "richgate_12f_decl_sha256" in parsed and parsed["richgate_12f_decl_sha256"] is not None
    if has_top_12f_digest and not _is_valid_sha256_hex(parsed["richgate_12f_decl_sha256"]):
        return "invalid", ["richgate_12f_decl_sha256 must be a 64-hex SHA-256 string"]

    has_tree2_digest = "tree2_draft_sha256" in parsed and parsed["tree2_draft_sha256"] is not None
    if has_tree2_digest and not _is_lower_sha256_hex(parsed["tree2_draft_sha256"]):
        return "invalid", ["tree2_draft_sha256 must be a lowercase 64-hex SHA-256 string"]

    has_tree2_budget_digest = "tree2_budget_sha256" in parsed and parsed["tree2_budget_sha256"] is not None
    if has_tree2_budget_digest and not _is_lower_sha256_hex(parsed["tree2_budget_sha256"]):
        return "invalid", ["tree2_budget_sha256 must be a lowercase 64-hex SHA-256 string"]

    has_tree2 = "tree2_draft_gate" in parsed and parsed["tree2_draft_gate"] is not None
    tree2_errs: list[str] = []
    if has_tree2:
        tree2_obj = parsed.get("tree2_draft_gate")
        tree2_errs = _validate_tree2_draft_gate(tree2_obj)
        if not has_tree2_digest:
            tree2_errs.append("tree2_draft_gate requires top-level tree2_draft_sha256")
        elif isinstance(tree2_obj, Mapping):
            try:
                expected_top_sha = _canonical_json_sha256(tree2_obj)
            except (TypeError, ValueError):
                tree2_errs.append("tree2_draft_gate cannot be canonically hashed")
            else:
                if parsed["tree2_draft_sha256"] != expected_top_sha:
                    tree2_errs.append("tree2_draft_sha256 mismatches canonical tree2_draft_gate digest")
            nested_sha = tree2_obj.get("tree2_draft_sha256")
            if (
                isinstance(nested_sha, str)
                and _is_lower_sha256_hex(nested_sha)
                and nested_sha != parsed["tree2_draft_sha256"]
            ):
                tree2_errs.append("tree2_draft_sha256 mismatches nested tree2_draft_gate.tree2_draft_sha256")
    elif has_tree2_digest:
        tree2_errs = ["orphan tree2_draft_sha256 present while tree2_draft_gate is inactive"]

    has_cplm_budget = "cplm_tree2_budget_controller" in parsed and parsed["cplm_tree2_budget_controller"] is not None
    has_short_budget = "tree2_budget_controller" in parsed and parsed["tree2_budget_controller"] is not None
    has_tree2_budget = has_cplm_budget or has_short_budget
    if has_cplm_budget and has_short_budget:
        tree2_errs.append(
            "multiple tree2 budget controller keys populated simultaneously: cplm_tree2_budget_controller, tree2_budget_controller"
        )
    elif has_tree2_budget:
        budget_obj = (
            parsed.get("cplm_tree2_budget_controller")
            if has_cplm_budget
            else parsed.get("tree2_budget_controller")
        )
        tree2_errs.extend(_validate_tree2_budget_controller(budget_obj))
        if not has_tree2_budget_digest:
            tree2_errs.append("tree2_budget_controller requires top-level tree2_budget_sha256")
        elif isinstance(budget_obj, Mapping):
            try:
                expected_budget_sha = _canonical_json_sha256(budget_obj)
            except (TypeError, ValueError):
                tree2_errs.append("tree2_budget_controller cannot be canonically hashed")
            else:
                if parsed["tree2_budget_sha256"] != expected_budget_sha:
                    tree2_errs.append("tree2_budget_sha256 mismatches canonical tree2_budget_controller digest")
            nested_budget_sha = budget_obj.get("tree2_budget_sha256")
            if (
                isinstance(nested_budget_sha, str)
                and _is_lower_sha256_hex(nested_budget_sha)
                and nested_budget_sha != parsed["tree2_budget_sha256"]
            ):
                tree2_errs.append(
                    "tree2_budget_sha256 mismatches nested tree2_budget_controller.tree2_budget_sha256"
                )
    elif has_tree2_budget_digest:
        tree2_errs.append("orphan tree2_budget_sha256 present while tree2_budget_controller is inactive")

    has_lazy_pregate_digest = (
        "tree2_lazy_pregate_sha256" in parsed and parsed["tree2_lazy_pregate_sha256"] is not None
    )
    if has_lazy_pregate_digest and not _is_lower_sha256_hex(parsed["tree2_lazy_pregate_sha256"]):
        tree2_errs.append("tree2_lazy_pregate_sha256 must be a lowercase 64-hex SHA-256 string")
    has_lazy_pregate = "tree2_lazy_pregate" in parsed and parsed["tree2_lazy_pregate"] is not None
    if has_lazy_pregate:
        pregate_obj = parsed.get("tree2_lazy_pregate")
        tree2_errs.extend(_validate_tree2_lazy_pregate(pregate_obj))
        if not has_lazy_pregate_digest:
            tree2_errs.append("tree2_lazy_pregate requires top-level tree2_lazy_pregate_sha256")
        elif isinstance(pregate_obj, Mapping):
            try:
                expected_pregate_sha = _canonical_json_sha256(pregate_obj)
            except (TypeError, ValueError):
                tree2_errs.append("tree2_lazy_pregate cannot be canonically hashed")
            else:
                if parsed["tree2_lazy_pregate_sha256"] != expected_pregate_sha:
                    tree2_errs.append(
                        "tree2_lazy_pregate_sha256 mismatches canonical tree2_lazy_pregate digest"
                    )
            nested_pregate_sha = pregate_obj.get("tree2_lazy_pregate_sha256")
            if (
                isinstance(nested_pregate_sha, str)
                and _is_lower_sha256_hex(nested_pregate_sha)
                and nested_pregate_sha != parsed["tree2_lazy_pregate_sha256"]
            ):
                tree2_errs.append(
                    "tree2_lazy_pregate_sha256 mismatches nested tree2_lazy_pregate.tree2_lazy_pregate_sha256"
                )
    elif has_lazy_pregate_digest:
        tree2_errs.append("orphan tree2_lazy_pregate_sha256 present while tree2_lazy_pregate is inactive")

    # Seam 1: dispatch on the POPULATED variant object, ignoring null legacy keys.
    active_variants: list[tuple[str, str, str, int, int, object]] = []
    malformed_variant_keys: list[str] = []
    for var_key, var_schema, var_digest_key, var_nw, var_nf in _RICHGATE_VARIANTS:
        if var_key in parsed and parsed[var_key] is not None:
            if isinstance(parsed[var_key], Mapping):
                active_variants.append((var_key, var_schema, var_digest_key, var_nw, var_nf, parsed[var_key]))
            else:
                malformed_variant_keys.append(var_key)
    if malformed_variant_keys:
        return "invalid", [
            f"richgate gate entry {malformed_variant_keys[0]} must be a JSON object or null"
        ] + tree2_errs
    if len(active_variants) > 1:
        names = ", ".join(v[0] for v in active_variants)
        return "invalid", [f"multiple richgate variants populated simultaneously: {names}"] + tree2_errs

    schema_direct = parsed.get("schema_version")
    selected_digest_key: str | None = None
    has_6f_active = any(v[0] == "contextual_richgate_6f" for v in active_variants)
    has_10f_active = any(v[0] == "contextual_richgate_10f_noc3" for v in active_variants)
    has_12f_active = any(v[0] == "contextual_richgate_12f_decl" for v in active_variants)
    if not active_variants and isinstance(schema_direct, str):
        for var_key, var_schema, var_digest_key, _nw, _nf in _RICHGATE_VARIANTS:
            if schema_direct == var_schema:
                has_6f_active = var_key == "contextual_richgate_6f"
                has_10f_active = var_key == "contextual_richgate_10f_noc3"
                has_12f_active = var_key == "contextual_richgate_12f_decl"
                selected_digest_key = var_digest_key
                break
    if has_top_digest and not has_6f_active:
        return "invalid", ["orphan richgate_sha256 present while contextual_richgate_6f is inactive"] + tree2_errs
    if has_top_10f_digest and not has_10f_active:
        return "invalid", ["orphan richgate_10f_noc3_sha256 present while contextual_richgate_10f_noc3 is inactive"] + tree2_errs
    if has_top_12f_digest and not has_12f_active:
        return "invalid", ["orphan richgate_12f_decl_sha256 present while contextual_richgate_12f_decl is inactive"] + tree2_errs

    gate_obj: object
    expected_inner_schema: str | None = None
    if active_variants:
        _vk, expected_inner_schema, selected_digest_key, _nw, _nf, gate_obj = active_variants[0]
        if (
            "schema_version" in parsed
            and parsed["schema_version"] is not None
            and schema_direct not in (_CPLM_LEX_ACTIVATION_SCHEMA, expected_inner_schema)
        ):
            return "invalid", [
                f"conflicting outer schema_version {schema_direct!r} for wrapper key {_vk} "
                f"(expected {expected_inner_schema} or {_CPLM_LEX_ACTIVATION_SCHEMA})"
            ] + tree2_errs
    elif not active_variants and (has_tree2 or has_tree2_budget or has_lazy_pregate) and selected_digest_key is None:
        if tree2_errs:
            return "invalid", tree2_errs
        return "valid", []
    elif "schema_version" in parsed:
        gate_obj = parsed
    else:
        if tree2_errs:
            return "invalid", tree2_errs
        if has_tree2 or has_tree2_budget or has_lazy_pregate:
            return "valid", []
        return "inactive", []

    if gate_obj is None:
        if tree2_errs:
            return "invalid", tree2_errs
        if has_tree2 or has_tree2_budget or has_lazy_pregate:
            return "valid", []
        return "inactive", []
    if not isinstance(gate_obj, Mapping):
        return "invalid", ["richgate gate entry must be a JSON object or null"]

    for dkey in ("richgate_sha256", "richgate_10f_noc3_sha256", "richgate_12f_decl_sha256"):
        if dkey in gate_obj and gate_obj[dkey] is not None:
            if not _is_valid_sha256_hex(gate_obj[dkey]):
                return "invalid", [f"nested {dkey} must be a 64-hex SHA-256 string"]
    if selected_digest_key is not None:
        top_sha = parsed.get(selected_digest_key)
        nested_sha = gate_obj.get(selected_digest_key)
        if (
            isinstance(top_sha, str)
            and isinstance(nested_sha, str)
            and _is_valid_sha256_hex(top_sha)
            and _is_valid_sha256_hex(nested_sha)
            and top_sha.lower() != nested_sha.lower()
        ):
            return "invalid", [f"{selected_digest_key} mismatches nested {selected_digest_key}"]

    schema = gate_obj.get("schema_version")
    if expected_inner_schema is not None and schema != expected_inner_schema:
        return "invalid", [
            f"richgate inner schema_version {schema!r} does not match wrapper key (expected {expected_inner_schema})"
        ]
    if schema == _RICHGATE_12F_DECL_SCHEMA:
        errs_12f = _validate_richgate_12f_decl(gate_obj)
        if has_top_12f_digest and has_12f_active and active_variants:
            top_12f_sha = parsed.get("richgate_12f_decl_sha256")
            if not _is_lower_sha256_hex(top_12f_sha):
                errs_12f.append("richgate_12f_decl_sha256 must be a lowercase 64-hex SHA-256 string")
            else:
                try:
                    expected_12f_sha = _canonical_json_sha256(gate_obj)
                except (TypeError, ValueError):
                    errs_12f.append("contextual_richgate_12f_decl cannot be canonically hashed")
                else:
                    if top_12f_sha != expected_12f_sha:
                        errs_12f.append(
                            "richgate_12f_decl_sha256 mismatches canonical contextual_richgate_12f_decl digest"
                        )
        errs_12f.extend(tree2_errs)
        if errs_12f:
            return "invalid", errs_12f
        return "valid", []

    if schema == "contextual_richgate_6f_v1":
        n_weights, n_feats = 6, 5
    elif schema == "contextual_richgate_10f_noc3_v1":
        n_weights, n_feats = 10, 9
    else:
        return "invalid", [
            "unsupported richgate schema_version (expected contextual_richgate_6f_v1, contextual_richgate_10f_noc3_v1, or contextual_richgate_12f_decl_v1)"
        ]

    errs: list[str] = []
    if "param_bytes" in gate_obj:
        pb = gate_obj["param_bytes"]
        if type(pb) is not int or pb <= 0:
            errs.append("richgate param_bytes must be a positive integer (not float or bool)")

    weights = gate_obj.get("weights")
    if not isinstance(weights, list) or len(weights) != n_weights or not all(
        _is_valid_fp32_value(v) for v in weights
    ):
        errs.append(f"richgate weights must contain {n_weights} finite float32 values")

    fmean = gate_obj.get("feature_mean")
    if not isinstance(fmean, list) or len(fmean) != n_feats or not all(
        _is_valid_fp32_value(v) for v in fmean
    ):
        errs.append(f"richgate feature_mean must contain {n_feats} finite float32 values")

    fstd = gate_obj.get("feature_std")
    if not isinstance(fstd, list) or len(fstd) != n_feats or not all(
        _is_valid_fp32_value(v, min_value=_FP32_MIN_STD) for v in fstd
    ):
        errs.append(f"richgate feature_std must contain {n_feats} finite float32 values > 1e-12")

    if "feature_names" in gate_obj:
        fnames = gate_obj["feature_names"]
        if schema == "contextual_richgate_6f_v1":
            if fnames != list(_CANONICAL_RICHGATE_6F_FEATURES):
                errs.append("richgate feature_names do not match canonical 6f order")
        elif schema == "contextual_richgate_10f_noc3_v1":
            canonical_10 = list(_CANONICAL_RICHGATE_10F_FEATURES)
            alias_10 = list(_CANONICAL_RICHGATE_10F_FEATURES)
            alias_10[2] = "log1p_lex_max_item"
            if fnames != canonical_10 and fnames != alias_10:
                errs.append("richgate feature_names do not match canonical 10f_noc3 order")

    errs.extend(tree2_errs)
    if errs:
        return "invalid", errs
    return "valid", []


def _tree2_receipt_statuses(raw_json: object, rg_errors: list[str]) -> tuple[str, str]:
    """Derive closed ``(tree2_budget_status, tree2_lazy_pregate_status)`` enums."""
    if not isinstance(raw_json, str) or not raw_json.strip():
        return "inactive", "inactive"
    if len(raw_json.encode("utf-8")) > _MAX_RICHGATE_JSON_BYTES:
        return "inactive", "inactive"
    try:
        parsed = json.loads(raw_json)
    except (ValueError, RecursionError):
        return "inactive", "inactive"
    if not isinstance(parsed, Mapping):
        return "inactive", "inactive"
    has_budget = (
        ("cplm_tree2_budget_controller" in parsed and parsed["cplm_tree2_budget_controller"] is not None)
        or ("tree2_budget_controller" in parsed and parsed["tree2_budget_controller"] is not None)
        or ("tree2_budget_sha256" in parsed and parsed["tree2_budget_sha256"] is not None)
    )
    has_pregate = (
        ("tree2_lazy_pregate" in parsed and parsed["tree2_lazy_pregate"] is not None)
        or ("tree2_lazy_pregate_sha256" in parsed and parsed["tree2_lazy_pregate_sha256"] is not None)
    )
    budget_bad = any("tree2_budget" in err for err in rg_errors)
    pregate_bad = any("tree2_lazy_pregate" in err for err in rg_errors)
    budget_status = "inactive" if not has_budget else ("invalid" if budget_bad else "active")
    pregate_status = "inactive" if not has_pregate else ("invalid" if pregate_bad else "active")
    return budget_status, pregate_status


W2_REPACK_BUNDLE_LINK_SCHEMA = "orrery_w2_repack_bundle_link_v1"
W2_FIXTURE_RECEIPT_SCHEMA = "orrery_w2_repack_fixture_v1"
W2_REPACK_META_KEY = "orrery_w2_repack_receipt"
W2_REPACK_SHA_META_KEY = "orrery_w2_repack_sha256"
W2_PQ2_BYTES = 34
W2_Q4_BYTES = 18
_W2_MAX_SIDECAR_BYTES = 64 * 1024 * 1024
_W2_MAX_RECEIPT_BYTES = 65_536
_W2_READ_CHUNK_BYTES = 1024 * 1024
_W2_REQUIRED_KEYS = frozenset({
    "schema",
    "format",
    "blocks",
    "had32_groups",
    "wire_bytes",
    "wire_sha256",
    "sidecar_basename",
})
_W2_FIXTURE_RECEIPT_KEYS = frozenset({
    "schema",
    "mode",
    "blocks",
    "elements",
    "bytes_per_block",
    "packed_bytes",
    "input_f32_sha256",
    "packed_sha256",
    "output_bin_name",
    "receipt_sha256",
})


def _is_safe_w2_basename(value: object) -> bool:
    if not isinstance(value, str) or not value or value in (".", ".."):
        return False
    if "\x00" in value or "/" in value or "\\" in value or ":" in value:
        return False
    if len(value) > 255:
        return False
    return Path(value).name == value


def _w2_invalid(errors: list[str]) -> dict[str, object]:
    return {
        "status": "invalid",
        "schema": None,
        "format": None,
        "blocks": 0,
        "had32_groups": 0,
        "wire_bytes": 0,
        "execution_tier": None,
        "errors": list(errors),
    }


def _is_reparse_or_link(path_str: str, info: os.stat_result) -> bool:
    is_junction = hasattr(os.path, "isjunction") and os.path.isjunction(path_str)
    return (
        os.path.islink(path_str)
        or is_junction
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR)
    )


def _has_parent_traversal(raw_path: str) -> bool:
    norm_seps = raw_path.replace("\\", "/")
    return any(part == ".." for part in norm_seps.split("/"))


def _pin_root_dir(
    allowed_root: Path | str,
) -> tuple[str | None, str | None, str | None, str | None, list[str]]:
    """Verify ``allowed_root`` and all its ancestors are non-link directories.

    Returns ``(root_real, root_pfx, root_nc, root_pfx_nc, errors)`` without
    embedding raw host filesystem paths in returned error strings.
    """
    root_str = str(allowed_root)
    if "\x00" in root_str:
        return None, None, None, None, ["w2 allowed_root contains NUL byte"]
    if _has_parent_traversal(root_str):
        return None, None, None, None, ["w2 allowed_root traversal component refused"]

    try:
        root_abs = os.path.abspath(root_str)
    except OSError as exc:
        return None, None, None, None, [f"cannot resolve w2 allowed_root ({exc.__class__.__name__})"]

    root_path_obj = Path(root_abs)
    anchor = root_path_obj.anchor
    if not anchor:
        return None, None, None, None, ["w2 allowed_root must have an absolute anchor"]
    comp_path = Path(anchor)
    # Inspect anchor and every ancestor up to root_abs before calling realpath.
    chain_parts = list(root_path_obj.parts[1:])
    chain_targets = [str(comp_path)]
    for part in chain_parts:
        comp_path = comp_path / part
        chain_targets.append(str(comp_path))
    for idx, comp in enumerate(chain_targets):
        try:
            cinfo = os.lstat(comp)
        except FileNotFoundError:
            return None, None, None, None, ["w2 allowed_root directory missing"]
        except OSError as exc:
            return None, None, None, None, [f"cannot stat w2 allowed_root ({exc.__class__.__name__})"]
        if _is_reparse_or_link(comp, cinfo):
            return None, None, None, None, ["w2 allowed_root symlink or reparse point refused"]
        if idx == len(chain_targets) - 1 and not stat.S_ISDIR(cinfo.st_mode):
            return None, None, None, None, ["w2 allowed_root is not a directory"]

    try:
        root_real = os.path.realpath(root_abs)
        root_real_linfo = os.lstat(root_real)
    except OSError as exc:
        return None, None, None, None, [f"cannot resolve w2 allowed_root realpath ({exc.__class__.__name__})"]
    if _is_reparse_or_link(root_real, root_real_linfo):
        return None, None, None, None, ["w2 allowed_root symlink or reparse point refused"]
    if not stat.S_ISDIR(root_real_linfo.st_mode):
        return None, None, None, None, ["w2 allowed_root is not a directory"]

    root_pfx = root_real if root_real.endswith(("\\", "/")) else root_real + os.sep
    root_nc = os.path.normcase(root_real)
    root_pfx_nc = os.path.normcase(root_pfx)
    if len(root_pfx) != len(root_pfx_nc):
        return None, None, None, None, ["w2 allowed_root case-fold length mismatch"]
    return root_real, root_pfx, root_nc, root_pfx_nc, []


def _pin_sidecar_parent_under_root(
    sidecar_path: Path,
    allowed_root: Path | str,
) -> tuple[Path | None, Path | None, list[str]]:
    """Pin ``sidecar_path.parent`` inside a verified non-link ``allowed_root``.

    Preserves exact on-disk NTFS casing, rejects symlink/junction/reparse
    components along the chain, and enforces direct ``startswith`` checks
    without embedding raw host filesystem paths in returned error strings.
    """
    sc_str = str(sidecar_path)
    if "\x00" in sc_str:
        return None, None, ["w2 sidecar_path contains NUL byte"]
    if _has_parent_traversal(sc_str):
        return None, None, ["w2 sidecar_path traversal component refused"]

    root_real, root_pfx, root_nc, root_pfx_nc, root_errors = _pin_root_dir(allowed_root)
    if (
        root_errors
        or root_real is None
        or root_pfx is None
        or root_nc is None
        or root_pfx_nc is None
    ):
        return None, None, root_errors or ["w2 allowed_root invalid"]

    try:
        sc_abs = os.path.abspath(sc_str)
    except OSError as exc:
        return None, None, [f"cannot resolve w2 sidecar_path ({exc.__class__.__name__})"]
    sc_nc = os.path.normcase(sc_abs)
    if not sc_nc.startswith(root_pfx_nc):
        return None, None, ["w2 sidecar_path escapes allowed_root"]

    rel_str = sc_abs[len(root_pfx):]
    rel_parts = [p for p in rel_str.replace("/", os.sep).replace("\\", os.sep).split(os.sep) if p]
    if not rel_parts:
        return None, None, ["w2 sidecar_path escapes allowed_root"]

    cur = root_real
    for part in rel_parts[:-1]:
        if part in (".", "..") or "\x00" in part:
            return None, None, ["w2 sidecar_path traversal component refused"]
        cur = os.path.join(cur, part)
        cur_nc = os.path.normcase(cur)
        if not cur_nc.startswith(root_pfx_nc):
            return None, None, ["w2 sidecar_path escapes allowed_root"]
        if not cur.startswith(root_pfx):
            return None, None, ["w2 sidecar_path escapes allowed_root"]
        try:
            cinfo = os.lstat(cur)
        except FileNotFoundError:
            return None, None, ["w2 sidecar parent directory missing"]
        except OSError as exc:
            return None, None, [f"cannot stat w2 sidecar parent ({exc.__class__.__name__})"]
        if _is_reparse_or_link(cur, cinfo):
            return None, None, ["w2 sidecar parent symlink or reparse point refused"]
        if not stat.S_ISDIR(cinfo.st_mode):
            return None, None, ["w2 sidecar parent is not a directory"]

    leaf = rel_parts[-1]
    if leaf in (".", "..") or "\x00" in leaf:
        return None, None, ["w2 sidecar_path traversal component refused"]
    sc_cand = os.path.join(cur, leaf)
    sc_cand_nc = os.path.normcase(sc_cand)
    if not sc_cand_nc.startswith(root_pfx_nc):
        return None, None, ["w2 sidecar_path escapes allowed_root"]
    if not sc_cand.startswith(root_pfx):
        return None, None, ["w2 sidecar_path escapes allowed_root"]
    try:
        sc_linfo = os.lstat(sc_cand)
    except FileNotFoundError:
        sc_linfo = None
    except OSError as exc:
        return None, None, [f"cannot stat w2 sidecar_path ({exc.__class__.__name__})"]
    if sc_linfo is not None and _is_reparse_or_link(sc_cand, sc_linfo):
        return None, None, ["w2 sidecar_path symlink or reparse point refused"]

    try:
        parent_real = os.path.realpath(cur)
        sc_real = os.path.realpath(sc_cand)
    except OSError as exc:
        return None, None, [f"cannot resolve w2 sidecar realpath ({exc.__class__.__name__})"]
    parent_real_nc = os.path.normcase(parent_real)
    if parent_real != root_real:
        if not parent_real.startswith(root_pfx):
            return None, None, ["w2 sidecar parent realpath escapes allowed_root"]
    if parent_real_nc != root_nc:
        if not parent_real_nc.startswith(root_pfx_nc):
            return None, None, ["w2 sidecar parent realpath escapes allowed_root"]
    sc_real_nc = os.path.normcase(sc_real)
    if not sc_real_nc.startswith(root_pfx_nc):
        return None, None, ["w2 sidecar_path realpath escapes allowed_root"]
    if not sc_real.startswith(root_pfx):
        return None, None, ["w2 sidecar_path realpath escapes allowed_root"]

    return Path(parent_real), Path(root_real), []


def _stream_hash_w2_companion(
    w2_path: Path,
    parent_dir: Path,
    *,
    expected_bytes: int,
    expected_sha256: str,
    allowed_root: Path | None = None,
) -> list[str]:
    """Open co-located ``.w2.bin`` companion via ``build_open_intent`` and stream-hash (zero mmap)."""
    from sonder_runtime.application.security.race_resistant_paths import (
        RaceResistanceError,
        build_open_intent,
    )

    try:
        parent_abs = os.path.abspath(str(parent_dir))
        target_abs = os.path.abspath(str(w2_path))
    except OSError as exc:
        return [f"cannot resolve w2 companion path ({exc.__class__.__name__})"]
    parent_abs_nc = os.path.normcase(parent_abs)
    target_abs_nc = os.path.normcase(target_abs)
    parent_abs_pfx = parent_abs.rstrip("\\/") + os.sep
    parent_abs_pfx_nc = parent_abs_nc.rstrip("\\/") + os.sep
    if not target_abs_nc.startswith(parent_abs_pfx_nc):
        return ["w2 companion resolves outside parent directory"]
    if not target_abs.startswith(parent_abs_pfx):
        return ["w2 companion resolves outside parent directory"]

    root_pfx: str | None = None
    root_pfx_nc: str | None = None
    if allowed_root is not None:
        _r_real, root_pfx, _r_nc, root_pfx_nc, root_errors = _pin_root_dir(allowed_root)
        if root_errors or root_pfx is None or root_pfx_nc is None:
            return root_errors or ["w2 allowed_root invalid"]
        if not target_abs_nc.startswith(root_pfx_nc):
            return ["w2 companion resolves outside allowed_root"]
        if not target_abs.startswith(root_pfx):
            return ["w2 companion resolves outside allowed_root"]

    try:
        linfo = os.lstat(target_abs)
    except FileNotFoundError:
        return ["w2 companion file missing"]
    except OSError as exc:
        return [f"cannot stat w2 companion ({exc.__class__.__name__})"]

    if _is_reparse_or_link(target_abs, linfo):
        return ["w2 companion symlink or reparse point refused"]
    if not stat.S_ISREG(linfo.st_mode):
        return ["w2 companion is not a regular file"]

    try:
        parent_real = os.path.realpath(parent_abs)
        target_real = os.path.realpath(target_abs)
    except OSError as exc:
        return [f"cannot resolve w2 companion realpath ({exc.__class__.__name__})"]
    parent_real_nc = os.path.normcase(parent_real)
    target_real_nc = os.path.normcase(target_real)
    parent_pfx = parent_real.rstrip("\\/") + os.sep
    parent_pfx_nc = parent_real_nc.rstrip("\\/") + os.sep
    if not target_real_nc.startswith(parent_pfx_nc):
        return ["w2 companion realpath escapes parent directory"]
    if not target_real.startswith(parent_pfx):
        return ["w2 companion realpath escapes parent directory"]
    if root_pfx is not None and root_pfx_nc is not None:
        if not target_real_nc.startswith(root_pfx_nc):
            return ["w2 companion realpath escapes allowed_root"]
        if not target_real.startswith(root_pfx):
            return ["w2 companion realpath escapes allowed_root"]

    try:
        intent = build_open_intent(Path(target_real), [Path(parent_real)], operation="read")
    except (RaceResistanceError, OSError, ValueError) as exc:
        return [f"w2 companion open intent rejected ({exc.__class__.__name__})"]

    flags = intent.flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target_real, flags)
    except FileNotFoundError:
        return ["w2 companion file missing"]
    except OSError as exc:
        return [f"cannot open w2 companion ({exc.__class__.__name__})"]

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ["w2 companion is not a regular file"]
        if (st.st_dev, st.st_ino, st.st_size) != (linfo.st_dev, linfo.st_ino, linfo.st_size):
            return ["w2 companion changed between stat and open (TOCTOU refused)"]
        if getattr(st, "st_nlink", 1) > 1:
            return ["w2 companion hardlink refused (st_nlink > 1)"]
        file_size = int(st.st_size)
        if file_size > _W2_MAX_SIDECAR_BYTES:
            return ["w2 companion exceeds 64 MiB cap"]
        hasher = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, _W2_READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > _W2_MAX_SIDECAR_BYTES:
                return ["w2 companion exceeds 64 MiB cap"]
            hasher.update(chunk)
        st_after = os.fstat(fd)
        if int(st_after.st_size) != total:
            return ["w2 companion size changed during read (TOCTOU refused)"]
    except OSError as exc:
        return [f"cannot read w2 companion ({exc.__class__.__name__})"]
    finally:
        os.close(fd)

    if total != expected_bytes:
        return [f"w2 companion wire_bytes mismatch (expected {expected_bytes}, got {total})"]
    digest = hasher.hexdigest()
    if digest != expected_sha256:
        return ["w2 companion wire_sha256 mismatch"]
    return []


def _verify_w2_fixture_receipt(
    receipt_path: Path,
    parent_dir: Path,
    *,
    fmt: str,
    blocks: int,
    wire_bytes: int,
    wire_sha256: str,
    sidecar_basename: str,
    allowed_root: Path | None = None,
) -> list[str]:
    """Cross-verify optional co-located ``.w2.bin.receipt.json`` against ``orrery_w2_repack_fixture_v1``."""
    from sonder_runtime.application.security.race_resistant_paths import (
        RaceResistanceError,
        build_open_intent,
    )

    try:
        parent_abs = os.path.abspath(str(parent_dir))
        rec_abs = os.path.abspath(str(receipt_path))
    except OSError as exc:
        return [f"cannot resolve w2 receipt path ({exc.__class__.__name__})"]
    parent_abs_nc = os.path.normcase(parent_abs)
    rec_abs_nc = os.path.normcase(rec_abs)
    parent_abs_pfx = parent_abs.rstrip("\\/") + os.sep
    parent_abs_pfx_nc = parent_abs_nc.rstrip("\\/") + os.sep
    if not rec_abs_nc.startswith(parent_abs_pfx_nc):
        return ["w2 receipt resolves outside parent directory"]
    if not rec_abs.startswith(parent_abs_pfx):
        return ["w2 receipt resolves outside parent directory"]

    root_pfx: str | None = None
    root_pfx_nc: str | None = None
    if allowed_root is not None:
        _r_real, root_pfx, _r_nc, root_pfx_nc, root_errors = _pin_root_dir(allowed_root)
        if root_errors or root_pfx is None or root_pfx_nc is None:
            return root_errors or ["w2 allowed_root invalid"]
        if not rec_abs_nc.startswith(root_pfx_nc):
            return ["w2 receipt resolves outside allowed_root"]
        if not rec_abs.startswith(root_pfx):
            return ["w2 receipt resolves outside allowed_root"]

    try:
        linfo = os.lstat(rec_abs)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"cannot stat w2 receipt ({exc.__class__.__name__})"]

    if _is_reparse_or_link(rec_abs, linfo):
        return ["w2 receipt symlink or reparse point refused"]
    if not stat.S_ISREG(linfo.st_mode):
        return ["w2 receipt is not a regular file"]

    try:
        parent_real = os.path.realpath(parent_abs)
        rec_real = os.path.realpath(rec_abs)
    except OSError as exc:
        return [f"cannot resolve w2 receipt realpath ({exc.__class__.__name__})"]
    parent_real_nc = os.path.normcase(parent_real)
    rec_real_nc = os.path.normcase(rec_real)
    root_prefix = parent_real.rstrip("\\/") + os.sep
    root_prefix_nc = parent_real_nc.rstrip("\\/") + os.sep
    if not rec_real_nc.startswith(root_prefix_nc):
        return ["w2 receipt realpath escapes parent directory"]
    if not rec_real.startswith(root_prefix):
        return ["w2 receipt realpath escapes parent directory"]
    if root_pfx is not None and root_pfx_nc is not None:
        if not rec_real_nc.startswith(root_pfx_nc):
            return ["w2 receipt realpath escapes allowed_root"]
        if not rec_real.startswith(root_pfx):
            return ["w2 receipt realpath escapes allowed_root"]

    try:
        intent = build_open_intent(Path(rec_real), [Path(parent_real)], operation="read")
    except (RaceResistanceError, OSError, ValueError) as exc:
        return [f"w2 receipt open intent rejected ({exc.__class__.__name__})"]

    flags = (
        intent.flags
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(rec_real, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [f"cannot open w2 receipt ({exc.__class__.__name__})"]

    raw_chunks: list[bytes] = []
    total = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ["w2 receipt is not a regular file"]
        if getattr(st, "st_nlink", 1) != 1:
            return ["w2 receipt hardlink refused (st_nlink != 1)"]
        if (st.st_dev, st.st_ino) != (linfo.st_dev, linfo.st_ino):
            return ["w2 receipt changed between stat and open (TOCTOU refused)"]
        if int(st.st_size) > _W2_MAX_RECEIPT_BYTES:
            return ["w2 receipt exceeds 65536 byte cap"]
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > _W2_MAX_RECEIPT_BYTES:
                return ["w2 receipt exceeds 65536 byte cap"]
            raw_chunks.append(chunk)
        st_after = os.fstat(fd)
        if int(st_after.st_size) != total:
            return ["w2 receipt size changed during read (TOCTOU refused)"]
    except OSError as exc:
        return [f"cannot read w2 receipt ({exc.__class__.__name__})"]
    finally:
        os.close(fd)

    dup_found = False

    def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal dup_found
        out = dict(pairs)
        if len(out) != len(pairs):
            dup_found = True
        return out

    try:
        doc = json.loads(
            b"".join(raw_chunks).decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_nonfinite_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        return ["w2 receipt is not valid strict JSON"]
    if dup_found:
        return ["w2 receipt must not contain duplicate JSON keys"]
    if not isinstance(doc, dict) or set(doc.keys()) != _W2_FIXTURE_RECEIPT_KEYS:
        return ["w2 receipt keys do not match closed orrery_w2_repack_fixture_v1 contract"]

    expected_mode = "pq2" if fmt == "pq2_0" else "q4"
    expected_bpb = W2_PQ2_BYTES if fmt == "pq2_0" else W2_Q4_BYTES
    expected_elements = blocks * (128 if fmt == "pq2_0" else 32)
    if doc.get("schema") != W2_FIXTURE_RECEIPT_SCHEMA:
        return [f"w2 receipt schema must be {W2_FIXTURE_RECEIPT_SCHEMA}"]
    if doc.get("mode") != expected_mode:
        return [f"w2 receipt mode mismatch (expected {expected_mode})"]
    if type(doc.get("blocks")) is not int or doc.get("blocks") != blocks:
        return ["w2 receipt blocks mismatch"]
    if type(doc.get("bytes_per_block")) is not int or doc.get("bytes_per_block") != expected_bpb:
        return ["w2 receipt bytes_per_block mismatch"]
    if type(doc.get("elements")) is not int or doc.get("elements") != expected_elements:
        return ["w2 receipt elements mismatch"]
    if type(doc.get("packed_bytes")) is not int or doc.get("packed_bytes") != wire_bytes:
        return ["w2 receipt packed_bytes mismatch"]
    if not _is_lower_sha256_hex(doc.get("input_f32_sha256")):
        return ["w2 receipt input_f32_sha256 must be lowercase 64-hex SHA-256"]
    if doc.get("packed_sha256") != wire_sha256:
        return ["w2 receipt packed_sha256 mismatch"]
    if doc.get("output_bin_name") != sidecar_basename:
        return ["w2 receipt output_bin_name mismatch"]
    rec_sha = doc.get("receipt_sha256")
    if not _is_lower_sha256_hex(rec_sha):
        return ["w2 receipt receipt_sha256 must be lowercase 64-hex SHA-256"]
    body = {k: v for k, v in doc.items() if k != "receipt_sha256"}
    try:
        canonical_body = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return ["w2 receipt body cannot be serialized canonically"]
    if hashlib.sha256(canonical_body).hexdigest() != rec_sha:
        return ["w2 receipt canonical receipt_sha256 mismatch"]
    return []


def verify_w2_repack_bundle_link(
    meta: Mapping[object, object],
    *,
    sidecar_path: Path | None = None,
    allowed_root: Path | str | None = None,
    verify_sidecar_file: bool = True,
    igpu_available: bool = False,
    training_active: bool = True,
) -> dict[str, object]:
    """Validate optional ``orrery_w2_repack_bundle_link_v1`` metadata and co-located ``.w2.bin``."""
    has_receipt = W2_REPACK_META_KEY in meta
    has_sha = W2_REPACK_SHA_META_KEY in meta
    if not has_receipt and not has_sha:
        return {
            "status": "unlinked",
            "schema": None,
            "format": None,
            "blocks": 0,
            "had32_groups": 0,
            "wire_bytes": 0,
            "execution_tier": None,
            "errors": [],
        }
    if has_receipt != has_sha:
        return _w2_invalid([
            f"orphan {W2_REPACK_META_KEY}/{W2_REPACK_SHA_META_KEY} metadata (both keys required)"
        ])
    raw_receipt = meta.get(W2_REPACK_META_KEY)
    raw_sha = meta.get(W2_REPACK_SHA_META_KEY)
    if not _is_lower_sha256_hex(raw_sha):
        return _w2_invalid([f"{W2_REPACK_SHA_META_KEY} must be a lowercase 64-hex SHA-256 string"])
    if not isinstance(raw_receipt, str) or not raw_receipt:
        return _w2_invalid([f"{W2_REPACK_META_KEY} must be a non-empty canonical JSON string"])

    dup_found = False

    def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal dup_found
        out = dict(pairs)
        if len(out) != len(pairs):
            dup_found = True
        return out

    try:
        doc = json.loads(
            raw_receipt,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_nonfinite_constant,
        )
    except (ValueError, RecursionError):
        return _w2_invalid([f"{W2_REPACK_META_KEY} is not valid strict JSON"])
    if dup_found:
        return _w2_invalid([f"{W2_REPACK_META_KEY} must not contain duplicate JSON keys"])
    if not isinstance(doc, dict):
        return _w2_invalid([f"{W2_REPACK_META_KEY} must be a JSON object"])

    try:
        canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return _w2_invalid([f"{W2_REPACK_META_KEY} cannot be serialized canonically"])
    if raw_receipt != canonical:
        return _w2_invalid([f"{W2_REPACK_META_KEY} must be compact sorted-key canonical JSON"])
    if hashlib.sha256(raw_receipt.encode("utf-8")).hexdigest() != raw_sha:
        return _w2_invalid([f"{W2_REPACK_SHA_META_KEY} mismatches UTF-8 SHA-256 of {W2_REPACK_META_KEY}"])

    if set(doc.keys()) != _W2_REQUIRED_KEYS:
        return _w2_invalid([f"{W2_REPACK_META_KEY} keys do not match closed v1 contract"])
    if doc.get("schema") != W2_REPACK_BUNDLE_LINK_SCHEMA:
        return _w2_invalid([f"{W2_REPACK_META_KEY}.schema must be {W2_REPACK_BUNDLE_LINK_SCHEMA}"])

    fmt = doc.get("format")
    if fmt not in ("pq2_0", "q4_0"):
        return _w2_invalid([f"{W2_REPACK_META_KEY}.format must be 'pq2_0' or 'q4_0'"])

    blocks = doc.get("blocks")
    had32_groups = doc.get("had32_groups")
    wire_bytes = doc.get("wire_bytes")
    if (
        type(blocks) is not int
        or blocks < 0
        or type(had32_groups) is not int
        or had32_groups < 0
        or type(wire_bytes) is not int
        or wire_bytes < 0
    ):
        return _w2_invalid([f"{W2_REPACK_META_KEY} counts must be non-negative integers"])

    expected_groups = blocks * 4 if fmt == "pq2_0" else blocks
    expected_wire = blocks * W2_PQ2_BYTES if fmt == "pq2_0" else blocks * W2_Q4_BYTES
    if had32_groups != expected_groups:
        return _w2_invalid([
            f"{W2_REPACK_META_KEY}.had32_groups mismatch (expected {expected_groups}, got {had32_groups})"
        ])
    if wire_bytes != expected_wire:
        return _w2_invalid([
            f"{W2_REPACK_META_KEY}.wire_bytes mismatch (expected {expected_wire}, got {wire_bytes})"
        ])

    wire_sha256 = doc.get("wire_sha256")
    if not _is_lower_sha256_hex(wire_sha256):
        return _w2_invalid([f"{W2_REPACK_META_KEY}.wire_sha256 must be a lowercase 64-hex SHA-256 string"])
    assert isinstance(wire_sha256, str)

    sidecar_basename = doc.get("sidecar_basename")
    if not _is_safe_w2_basename(sidecar_basename):
        return _w2_invalid([f"{W2_REPACK_META_KEY}.sidecar_basename must be a plain safe filename"])
    assert isinstance(sidecar_basename, str)

    if sidecar_path is not None and verify_sidecar_file:
        pinned_root: Path | None = None
        if allowed_root is not None:
            pinned_parent, pinned_root, pin_errors = _pin_sidecar_parent_under_root(
                sidecar_path,
                allowed_root,
            )
            if pin_errors or pinned_parent is None or pinned_root is None:
                return _w2_invalid(pin_errors or ["w2 sidecar_path escapes allowed_root"])
            root_real = os.path.realpath(str(pinned_root))
            root_pfx = root_real if root_real.endswith(("\\", "/")) else root_real + os.sep
            root_pfx_nc = os.path.normcase(root_pfx)
            parent_dir = pinned_parent
            w2_path = parent_dir / sidecar_basename
            receipt_path = parent_dir / f"{sidecar_basename}.receipt.json"
            w2_nc = os.path.normcase(str(w2_path))
            rec_nc = os.path.normcase(str(receipt_path))
            if not w2_nc.startswith(root_pfx_nc):
                return _w2_invalid(["w2 companion resolves outside allowed_root"])
            if not str(w2_path).startswith(root_pfx):
                return _w2_invalid(["w2 companion resolves outside allowed_root"])
            if not rec_nc.startswith(root_pfx_nc):
                return _w2_invalid(["w2 receipt resolves outside allowed_root"])
            if not str(receipt_path).startswith(root_pfx):
                return _w2_invalid(["w2 receipt resolves outside allowed_root"])
        else:
            parent_dir = sidecar_path.parent
            w2_path = parent_dir / sidecar_basename
            receipt_path = parent_dir / f"{sidecar_basename}.receipt.json"
        file_errors = _stream_hash_w2_companion(
            w2_path,
            parent_dir,
            expected_bytes=wire_bytes,
            expected_sha256=wire_sha256,
            allowed_root=pinned_root,
        )
        if file_errors:
            return _w2_invalid(file_errors)
        receipt_errors = _verify_w2_fixture_receipt(
            receipt_path,
            parent_dir,
            fmt=fmt,
            blocks=blocks,
            wire_bytes=wire_bytes,
            wire_sha256=wire_sha256,
            sidecar_basename=sidecar_basename,
            allowed_root=pinned_root,
        )
        if receipt_errors:
            return _w2_invalid(receipt_errors)

    execution_tier = (
        "IGPU_RDNA2_AUX"
        if (had32_groups >= 2048 and igpu_available and not training_active)
        else "CPU_CCD1_AVX2"
    )
    return {
        "status": "verified",
        "schema": W2_REPACK_BUNDLE_LINK_SCHEMA,
        "format": fmt,
        "blocks": blocks,
        "had32_groups": had32_groups,
        "wire_bytes": wire_bytes,
        "execution_tier": execution_tier,
        "errors": [],
    }


def validate_cplm_header(
    header: Mapping[str, object],
    *,
    rans_prefix: bytes | None = None,
    header_len: int | None = None,
    file_size: int | None = None,
    sidecar_path: Path | None = None,
    allowed_root: Path | str | None = None,
    verify_sidecar_file: bool = True,
) -> tuple[list[str], dict[str, object]]:
    """Validate required CPLM metadata keys, Dirichlet gate shape, and optional ``rans_v1``."""
    errors: list[str] = []
    meta_raw = header.get("__metadata__")
    if not isinstance(meta_raw, Mapping):
        return ["missing __metadata__ object in CPLM header"], {}

    non_str_keys = sorted(
        str(k) for k, v in meta_raw.items() if not isinstance(k, str) or not isinstance(v, str)
    )
    if non_str_keys:
        errors.append(
            f"__metadata__ values must be strings (invalid key(s): {', '.join(non_str_keys[:4])})"
        )

    missing = [key for key in REQUIRED_METADATA_KEYS if key not in meta_raw]
    if missing:
        errors.append(f"missing required metadata key(s): {', '.join(missing)}")

    dim = _parse_positive_int_meta(meta_raw.get("orrery_cplm_dim"))
    if "orrery_cplm_dim" in meta_raw and (dim is None or dim < 2 or dim > 512 or (dim % 2) != 0):
        errors.append("invalid orrery_cplm_dim (expected even integer in 2..512)")

    use_induction = _parse_bool_meta(meta_raw.get("orrery_cplm_use_induction"))
    if "orrery_cplm_use_induction" in meta_raw and use_induction is None:
        errors.append("invalid orrery_cplm_use_induction (expected '0' or '1')")

    use_novel_lex = _parse_bool_meta(meta_raw.get("orrery_cplm_use_novel_lexical_mem"))
    if "orrery_cplm_use_novel_lexical_mem" in meta_raw and use_novel_lex is None:
        errors.append("invalid orrery_cplm_use_novel_lexical_mem (expected '0' or '1')")

    lex_raw = meta_raw.get("orrery_cplm_lex_format")
    lex_format = lex_raw.strip() if isinstance(lex_raw, str) else ""
    if use_novel_lex is True:
        if "orrery_cplm_lex_format" not in meta_raw:
            errors.append("missing required metadata key(s): orrery_cplm_lex_format")
        elif lex_format not in VALID_LEX_FORMATS:
            errors.append(
                "invalid orrery_cplm_lex_format (expected one of csr_v1, dense_v1, rans_v1)"
            )
    elif "orrery_cplm_lex_format" in meta_raw and lex_format not in VALID_LEX_FORMATS:
        errors.append(
            "invalid orrery_cplm_lex_format (expected one of csr_v1, dense_v1, rans_v1)"
        )

    def _read_opt_bool(key: str) -> tuple[bool, bool]:
        if key not in meta_raw:
            return False, True
        parsed_flag = _parse_bool_meta(meta_raw.get(key))
        if parsed_flag is None:
            errors.append(f"invalid {key} (expected '0' or '1')")
            return False, False
        return parsed_flag, True

    use_uncertainty, uncertainty_ok = _read_opt_bool("orrery_cplm_use_uncertainty_gate")
    use_dirichlet, dirichlet_valid = _read_opt_bool("orrery_cplm_use_dirichlet_backoff")
    use_mkn, mkn_ok = _read_opt_bool("orrery_cplm_use_mkn_backoff")
    use_skip_bigram, skip_ok = _read_opt_bool("orrery_cplm_use_skip_bigram")
    use_rich_lex_gate, rich_ok = _read_opt_bool("orrery_cplm_use_rich_lex_gate")
    use_subword_morph, morph_ok = _read_opt_bool("orrery_cplm_use_subword_morphology")
    gate_flags_valid = uncertainty_ok and dirichlet_valid and mkn_ok and skip_ok and rich_ok and morph_ok
    if use_dirichlet and use_mkn:
        gate_flags_valid = False
        errors.append(
            "conflicting metadata: orrery_cplm_use_dirichlet_backoff and orrery_cplm_use_mkn_backoff are mutually exclusive"
        )

    if use_novel_lex is True and lex_format == "dense_v1":
        if use_mkn or use_skip_bigram or use_subword_morph:
            errors.append(
                "dense_v1 is incompatible with mkn_backoff, skip_bigram, or subword_morphology (use csr_v1 or rans_v1)"
            )

    score_enc_raw = meta_raw.get("orrery_cplm_lex_score_encoding")
    score_enc = score_enc_raw.strip() if isinstance(score_enc_raw, str) else ""
    companion_kind_raw = meta_raw.get("cplm_companion_kind")
    companion_kind = "unspecified"
    if companion_kind_raw is not None:
        if isinstance(companion_kind_raw, str):
            ck = companion_kind_raw.strip()
            if ck in ("deployable", "archive_only"):
                companion_kind = ck
            else:
                errors.append(
                    "invalid cplm_companion_kind (expected 'deployable' or 'archive_only')"
                )
        else:
            errors.append(
                "invalid cplm_companion_kind (expected 'deployable' or 'archive_only')"
            )

    vocab_size: int | None = None
    has_vocab_plain = "vocab_size" in meta_raw
    has_vocab_prefixed = "orrery_cplm_vocab_size" in meta_raw
    if has_vocab_plain or has_vocab_prefixed:
        v_plain = _parse_positive_int_meta(meta_raw.get("vocab_size")) if has_vocab_plain else None
        v_pref = _parse_positive_int_meta(meta_raw.get("orrery_cplm_vocab_size")) if has_vocab_prefixed else None
        if has_vocab_plain and v_plain is None:
            errors.append("invalid vocab_size (expected positive integer)")
        if has_vocab_prefixed and v_pref is None:
            errors.append("invalid orrery_cplm_vocab_size (expected positive integer)")
        if v_plain is not None and v_pref is not None and v_plain != v_pref:
            errors.append("conflicting vocab_size and orrery_cplm_vocab_size metadata")
        elif v_plain is not None:
            vocab_size = v_plain
        elif v_pref is not None:
            vocab_size = v_pref

    if companion_kind == "deployable":
        if vocab_size is None:
            errors.append("deployable CPLM companion requires positive vocab_size")
        if score_enc == "mkn_u16_v1" and not use_mkn:
            errors.append(
                "deployable CPLM companion requires orrery_cplm_use_mkn_backoff='1' "
                "when orrery_cplm_lex_score_encoding='mkn_u16_v1'"
            )

    if use_novel_lex is True and (use_mkn or score_enc == "mkn_u16_v1"):
        for tname, tentry in header.items():
            if not isinstance(tname, str) or not isinstance(tentry, Mapping):
                continue
            if (
                (tname.startswith("cplm_head.lex_") or tname.startswith("lex_"))
                and (tname.endswith("_cnts") or tname.endswith("_vals"))
                and tentry.get("dtype") == "U32"
            ):
                errors.append(f"{tname} dtype U32 is incompatible with MKN U16 encoding")

    if use_novel_lex is False:
        stray_lex = sorted(
            k
            for k in header
            if isinstance(k, str)
            and (
                k.startswith("lex_")
                or k.startswith("cplm_head.lex_")
                or k in (_GATE_TENSOR_NAME, "novel_lex_gate_proj.weight")
            )
        )
        if stray_lex:
            errors.append(
                f"unexpected lexical tensor(s) when orrery_cplm_use_novel_lexical_mem=0: {', '.join(stray_lex[:4])}"
            )
    elif "novel_lex_gate_proj.weight" in header:
        errors.append(
            f"unprefixed novel_lex_gate_proj.weight is not accepted (use canonical {_GATE_TENSOR_NAME})"
        )

    gate_entry = header.get(_GATE_TENSOR_NAME)
    if gate_flags_valid and use_novel_lex is True:
        expected_width = _expected_novel_lex_gate_width(
            use_dirichlet_backoff=use_dirichlet,
            use_mkn_backoff=use_mkn,
            use_skip_bigram=use_skip_bigram,
            use_rich_lex_gate=use_rich_lex_gate,
        )
        expected_shape = (1, expected_width)
        if not isinstance(gate_entry, Mapping):
            errors.append(f"missing {_GATE_TENSOR_NAME} tensor header")
        else:
            shape = _parse_shape(gate_entry.get("shape"))
            if shape != expected_shape:
                errors.append(
                    f"{_GATE_TENSOR_NAME} shape mismatch: expected {expected_shape} "
                    f"(dirichlet={use_dirichlet}, mkn={use_mkn}, skip={use_skip_bigram}, "
                    f"rich={use_rich_lex_gate}, morph={use_subword_morph}, "
                    f"companion_kind={companion_kind}), got {_format_shape(shape)}"
                )
        if companion_kind == "deployable" and use_subword_morph:
            morph_gate_name = "cplm_head.morph_gate_proj.weight"
            morph_gate_entry = header.get(morph_gate_name)
            if not isinstance(morph_gate_entry, Mapping):
                errors.append(
                    f"missing {morph_gate_name} tensor header for deployable companion "
                    f"with use_subword_morphology=1"
                )
            else:
                morph_shape = _parse_shape(morph_gate_entry.get("shape"))
                if morph_shape != (1, 14):
                    errors.append(
                        f"{morph_gate_name} shape mismatch: expected (1, 14) "
                        f"for deployable companion with use_subword_morphology=1, "
                        f"got {_format_shape(morph_shape)}"
                    )

    if gate_flags_valid and use_novel_lex is not True and companion_kind == "deployable" and use_subword_morph:
        morph_gate_name = "cplm_head.morph_gate_proj.weight"
        morph_gate_entry = header.get(morph_gate_name)
        if not isinstance(morph_gate_entry, Mapping):
            errors.append(
                f"missing {morph_gate_name} tensor header for deployable companion "
                f"with use_subword_morphology=1"
            )
        else:
            morph_shape = _parse_shape(morph_gate_entry.get("shape"))
            if morph_shape != (1, 14):
                errors.append(
                    f"{morph_gate_name} shape mismatch: expected (1, 14) "
                    f"for deployable companion with use_subword_morphology=1, "
                    f"got {_format_shape(morph_shape)}"
                )

    # Validate dtype, shape, data_offsets, exact byte span, file extent, and
    # non-overlap for EVERY tensor entry (including legacy csr_v1/dense_v1).
    spans: list[tuple[int, int, str]] = []
    for tname, tentry in header.items():
        if tname == "__metadata__":
            continue
        if not isinstance(tname, str):
            errors.append("header contains non-string tensor name")
            continue
        safe_name = _safe_tname(tname)
        if not isinstance(tentry, Mapping):
            errors.append(f"{safe_name} descriptor must be a mapping")
            continue
        if use_novel_lex is True and lex_format == "rans_v1" and tname == RANS_V1_TENSOR_NAME:
            # Detailed rANS checks run in _validate_rans_v1 below; still track valid span.
            r_offsets = _parse_data_offsets(tentry.get("data_offsets"))
            if r_offsets is not None:
                spans.append((r_offsets[0], r_offsets[1], safe_name))
            continue
        dtype_raw = tentry.get("dtype")
        itemsize = _DTYPE_ITEMSIZE.get(dtype_raw) if isinstance(dtype_raw, str) else None
        if itemsize is None:
            errors.append(f"{safe_name} has invalid dtype")
        raw_shape = tentry.get("shape")
        t_shape: tuple[int, ...] | None = None
        if isinstance(raw_shape, list) and all(
            isinstance(d, int) and not isinstance(d, bool) and d >= 0 for d in raw_shape
        ):
            t_shape = tuple(raw_shape)
        numel: int | None = None
        if t_shape is None:
            errors.append(f"{safe_name} has invalid shape")
        else:
            prod = 1
            for dim_val in t_shape:
                if dim_val == 0:
                    prod = 0
                    break
                prod *= dim_val
                if prod > _MAX_TENSOR_BYTES:
                    prod = -1
                    break
            if prod < 0:
                errors.append(f"{safe_name} shape product exceeds byte sanity cap")
            else:
                numel = prod
        allow_empty = numel == 0
        offsets = _parse_data_offsets(tentry.get("data_offsets"), allow_empty=allow_empty)
        if offsets is None:
            errors.append(f"{safe_name} has invalid data_offsets")
        else:
            start, end = offsets
            span = end - start
            if itemsize is not None and numel is not None:
                expected_bytes = numel * itemsize
                if span != expected_bytes:
                    errors.append(
                        f"{safe_name} data_offsets span ({span}) != shape*dtype ({expected_bytes})"
                    )
            if span > _MAX_TENSOR_BYTES:
                errors.append(f"{safe_name} exceeds byte sanity cap")
            if header_len is not None and file_size is not None and 8 + header_len + end > file_size:
                errors.append(f"{safe_name} data_offsets exceed file size")
            if end > start:
                spans.append((start, end, safe_name))
    spans.sort()
    for prev_idx in range(len(spans) - 1):
        p_start, p_end, p_name = spans[prev_idx]
        c_start, _c_end, c_name = spans[prev_idx + 1]
        if p_end > c_start:
            errors.append(
                f"overlapping tensor data_offsets between {p_name} [{p_start}, {p_end}) "
                f"and {c_name} [{c_start}, ...)"
            )

    summary: dict[str, object] = {
        "dim": dim,
        "lex_format": lex_format,
        "companion_kind": companion_kind,
        "vocab_size": vocab_size,
        "use_induction": use_induction,
        "use_uncertainty_gate": use_uncertainty,
        "use_novel_lexical_mem": use_novel_lex,
        "use_dirichlet_backoff": use_dirichlet,
        "use_mkn_backoff": use_mkn,
        "use_skip_bigram": use_skip_bigram,
        "use_rich_lex_gate": use_rich_lex_gate,
        "use_subword_morphology": use_subword_morph,
    }
    if use_novel_lex is True and lex_format == "rans_v1":
        rans_errors, rans_summary = _validate_rans_v1(
            header,
            meta_raw,
            rans_prefix=rans_prefix,
            header_len=header_len,
            file_size=file_size,
        )
        errors.extend(rans_errors)
        summary.update(rans_summary)
    if "orrery_cplm_lex_receipt_json" in meta_raw:
        raw_receipt = meta_raw.get("orrery_cplm_lex_receipt_json")
        rg_status, rg_errors = _validate_richgate_receipt_json(raw_receipt)
        budget_status, pregate_status = _tree2_receipt_statuses(raw_receipt, rg_errors)
        summary["richgate_status"] = rg_status
        summary["tree2_budget_status"] = budget_status
        summary["tree2_lazy_pregate_status"] = pregate_status
        errors.extend(rg_errors)
    else:
        summary["richgate_status"] = "inactive"
        summary["tree2_budget_status"] = "inactive"
        summary["tree2_lazy_pregate_status"] = "inactive"
    w2_res = verify_w2_repack_bundle_link(
        meta_raw,
        sidecar_path=sidecar_path,
        allowed_root=allowed_root,
        verify_sidecar_file=verify_sidecar_file,
    )
    summary["w2_bundle_status"] = w2_res["status"]
    if w2_res["status"] == "verified":
        summary["w2_bundle_format"] = w2_res["format"]
        summary["w2_bundle_blocks"] = w2_res["blocks"]
        summary["w2_bundle_had32_groups"] = w2_res["had32_groups"]
        summary["w2_bundle_wire_bytes"] = w2_res["wire_bytes"]
        summary["w2_bundle_execution_tier"] = w2_res["execution_tier"]
    elif w2_res["status"] == "invalid":
        w2_errs = w2_res.get("errors")
        if isinstance(w2_errs, list):
            errors.extend(str(e) for e in w2_errs)
    return errors, summary


_MAX_COMPANION_CONFIG_BYTES = 256 * 1024


def _inspect_companion_config(sidecar_path: Path) -> dict[str, object] | None:
    """Safely inspect a companion ``config.json`` beside ``sidecar_path`` (read-only, bounded)."""
    try:
        parent_abs = os.path.normcase(os.path.abspath(str(sidecar_path.parent)))
        parent_abs_pfx = parent_abs.rstrip(os.sep) + os.sep
        cfg_abs = os.path.normcase(os.path.abspath(os.path.join(parent_abs, "config.json")))
        if not cfg_abs.startswith(parent_abs_pfx):
            return None
        linfo = os.lstat(cfg_abs)
        is_junction = hasattr(os.path, "isjunction") and os.path.isjunction(cfg_abs)
        if (
            os.path.islink(cfg_abs)
            or is_junction
            or stat.S_ISLNK(linfo.st_mode)
            or bool(getattr(linfo, "st_file_attributes", 0) & _REPARSE_ATTR)
        ):
            return None
        parent_real = os.path.normcase(os.path.realpath(parent_abs))
        root_prefix = parent_real.rstrip(os.sep) + os.sep
        cfg_real = os.path.normcase(os.path.realpath(cfg_abs))
        if not cfg_real.startswith(root_prefix):
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(cfg_real, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_COMPANION_CONFIG_BYTES:
            return None
        raw = _read_exact(fd, int(info.st_size))
    except OSError:
        return None
    finally:
        os.close(fd)
    if raw is None or len(raw) > _MAX_COMPANION_CONFIG_BYTES:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, Mapping):
        return None

    warm_mode_raw = parsed.get("warm_append_mode")
    warm_mode = warm_mode_raw.strip().upper() if isinstance(warm_mode_raw, str) else None
    warm_progress_raw = parsed.get("warm_append_progress")
    incomplete_warm = False
    warm_progress_val: float | None = None
    if warm_mode in ("A1", "A2"):
        warm_progress_val = _as_finite_float(warm_progress_raw)
        if warm_progress_val is None or warm_progress_val != 1.0:
            incomplete_warm = True

    dpp = parsed.get("domain_posterior_proj")
    c3_active = bool(
        parsed.get("router_c3_solo_safe") is True
        or parsed.get("c3_solo_safe") is True
        or parsed.get("use_c3_solo_safe") is True
        or parsed.get("c3_mode") in (True, "solo_safe", "active")
        or (isinstance(dpp, Mapping) and dpp.get("enabled") is True)
    )
    return {
        "warm_append_mode": warm_mode,
        "warm_append_progress": warm_progress_val,
        "incomplete_warm_append": incomplete_warm,
        "c3_active": c3_active,
    }


def check_cplm_sidecar(
    *,
    config: object | None = None,
    env: Mapping[str, str] | None = None,
    redactor: Callable[[str], str] | None = None,
) -> dict[str, str]:
    """Inspect configured Orrery/CPLM sidecar header read-only without GPU or mmap."""
    target, source_kind = _resolve_target(config=config, env=env)
    if target is None:
        return {
            "status": STATUS_SKIPPED,
            "detail": "no local Orrery GGUF or CPLM sidecar configured",
        }

    name = _scrub(_basename(target), redactor)
    header, rans_prefix, header_len, file_size, error = _read_header_and_rans_prefix(target)
    if error == "missing":
        if source_kind == "explicit":
            return {
                "status": STATUS_WARN,
                "detail": _scrub(f"configured CPLM sidecar not found: {name}", redactor),
                "hint": _scrub(
                    f"verify {ENV_CPLM_SIDECAR} points to an existing .cplm.safetensors sidecar",
                    redactor,
                ),
            }
        return {
            "status": STATUS_WARN,
            "detail": _scrub(f"optional CPLM sidecar not found: {name}", redactor),
            "hint": _scrub(
                f"export the .cplm.safetensors sidecar alongside the GGUF model or unset {ENV_MODEL_PATH}",
                redactor,
            ),
        }
    if header is None:
        return {
            "status": STATUS_FAIL,
            "detail": _scrub(f"CPLM sidecar invalid ({name}): {error}", redactor),
            "hint": _scrub(
                "re-export the .cplm.safetensors sidecar as a regular file within the model directory",
                redactor,
            ),
        }

    errors, summary = validate_cplm_header(
        header,
        rans_prefix=rans_prefix,
        header_len=header_len,
        file_size=file_size,
        sidecar_path=target,
    )
    if errors:
        return {
            "status": STATUS_FAIL,
            "detail": _scrub(
                f"CPLM sidecar schema error ({name}): {'; '.join(errors)}",
                redactor,
            ),
            "hint": _scrub(
                "re-export the CPLM sidecar with matching orrery_cplm_* metadata and gate projection shape",
                redactor,
            ),
        }

    detail = (
        f"CPLM sidecar ready ({name}): dim={summary['dim']} "
        f"lex={summary['lex_format']} induction={summary['use_induction']} "
        f"novel_lex={summary['use_novel_lexical_mem']} "
        f"dirichlet={summary['use_dirichlet_backoff']} "
        f"richgate_status={summary.get('richgate_status', 'inactive')}"
    )
    if summary.get("companion_kind") not in (None, "unspecified"):
        detail += (
            f" companion_kind={summary['companion_kind']}"
            f" tree2_budget={summary.get('tree2_budget_status', 'inactive')}"
            f" tree2_lazy_pregate={summary.get('tree2_lazy_pregate_status', 'inactive')}"
        )
    if summary.get("lex_format") == "rans_v1":
        detail += (
            f" rans_raw_bytes={summary.get('rans_raw_bytes')}"
            f" rans_magic_ok={summary.get('rans_magic_ok')}"
            f" receipt={summary.get('has_receipt_sha256')}"
        )
    companion = _inspect_companion_config(target)
    if companion is not None:
        if companion["c3_active"]:
            detail += " c3_solo_safe=True"
        warm_mode = companion["warm_append_mode"]
        if companion["incomplete_warm_append"]:
            prog = companion["warm_append_progress"]
            prog_label = f"{prog}" if prog is not None else "invalid"
            return {
                "status": STATUS_WARN,
                "detail": _scrub(
                    f"CPLM sidecar valid but companion config has incomplete warm_append "
                    f"({name}): mode={warm_mode} progress={prog_label}"
                    + (" c3_solo_safe=True" if companion["c3_active"] else ""),
                    redactor,
                ),
                "hint": _scrub(
                    "finish the warm-append ramp to warm_append_progress=1.0 before exporting or serving",
                    redactor,
                ),
            }
        if warm_mode in ("A1", "A2"):
            detail += f" warm_append={warm_mode}@1.0"
    return {
        "status": STATUS_OK,
        "detail": _scrub(detail, redactor),
    }


__all__ = [
    "ENV_CPLM_SIDECAR",
    "ENV_MODEL_PATH",
    "MAX_HEADER_BYTES",
    "MAX_RANS_BLOB_BYTES",
    "RANS_V1_HEADER_BYTES",
    "RANS_V1_MAGIC",
    "RANS_V1_MODE_ANS",
    "RANS_V1_TENSOR_NAME",
    "RANS_V1_VOCAB_SIZE",
    "REQUIRED_METADATA_KEYS",
    "SIDECAR_SUFFIX",
    "VALID_LEX_FORMATS",
    "W2_PQ2_BYTES",
    "W2_Q4_BYTES",
    "W2_REPACK_BUNDLE_LINK_SCHEMA",
    "W2_REPACK_META_KEY",
    "W2_REPACK_SHA_META_KEY",
    "check_cplm_sidecar",
    "read_safetensors_header_only",
    "validate_cplm_header",
    "verify_w2_repack_bundle_link",
]

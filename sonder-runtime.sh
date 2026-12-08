#!/usr/bin/env sh
# Source this file from a Sonder launcher to select sealed runtimes first.

SONDER_RUNTIME_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -z "${SONDER_HOME:-}" ]; then
  if [ -n "${XDG_DATA_HOME:-}" ]; then
    SONDER_HOME="$XDG_DATA_HOME/sonder"
  elif [ "$(uname -s 2>/dev/null || true)" = "Darwin" ]; then
    sonder_native_home="${HOME:-$SONDER_RUNTIME_ROOT}/Library/Application Support/sonder"
    sonder_legacy_home="${HOME:-$SONDER_RUNTIME_ROOT}/.local/share/sonder"
    if [ -d "$sonder_legacy_home" ] && [ ! -e "$sonder_native_home" ]; then
      SONDER_HOME="$sonder_legacy_home"
    else
      SONDER_HOME="$sonder_native_home"
    fi
  else
    SONDER_HOME="${HOME:-$SONDER_RUNTIME_ROOT}/.local/share/sonder"
  fi
fi

case "$(uname -s 2>/dev/null || true)" in
  Darwin) sonder_platform=macos ;;
  Linux) sonder_platform=linux ;;
  *) sonder_platform=unknown ;;
esac
case "$(uname -m 2>/dev/null || true)" in
  x86_64|amd64) sonder_arch=x86_64 ;;
  arm64|aarch64) sonder_arch=arm64 ;;
  *) sonder_arch=unknown ;;
esac
sonder_identity="$sonder_platform-$sonder_arch"
SONDER_ENGINE_ROOT=${SONDER_ENGINE_BUNDLE:-}
case "$SONDER_ENGINE_ROOT" in
  */ENGINE-BUNDLE.json) SONDER_ENGINE_ROOT=$(dirname -- "$SONDER_ENGINE_ROOT") ;;
esac
if [ -z "$SONDER_ENGINE_ROOT" ] && [ -f "$SONDER_RUNTIME_ROOT/engine/$sonder_identity/ENGINE-BUNDLE.json" ]; then
  SONDER_ENGINE_ROOT="$SONDER_RUNTIME_ROOT/engine/$sonder_identity"
fi
if [ -z "$SONDER_ENGINE_ROOT" ] && [ -f "$SONDER_RUNTIME_ROOT/engine/ENGINE-BUNDLE.json" ]; then
  SONDER_ENGINE_ROOT="$SONDER_RUNTIME_ROOT/engine"
fi

sonder_configured_python=${SONDER_PYTHON:-}
sonder_host_python=$sonder_configured_python
if [ -z "$sonder_host_python" ]; then
  for candidate in \
    "$SONDER_RUNTIME_ROOT/venv/bin/python3" \
    "$SONDER_RUNTIME_ROOT/venv/bin/python"; do
    if [ -x "$candidate" ]; then sonder_host_python=$candidate; break; fi
  done
fi
if [ -z "$sonder_host_python" ]; then
  sonder_host_python=$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)
fi

sonder_verify_rc=0
sonder_verify_token=
unset SONDER_ENGINE_BUNDLE_VERIFIED
if [ -n "$SONDER_ENGINE_ROOT" ] && [ -z "$sonder_host_python" ]; then
  # No trusted interpreter can verify the bundle, and the bundled Python cannot
  # vouch for itself. Refuse unless the operator opted in explicitly.
  if [ "${SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED:-}" = "1" ]; then
    echo "[sonder] WARNING: SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED=1: running engine bundle $SONDER_ENGINE_ROOT WITHOUT integrity verification." >&2
  else
    echo "[sonder] ERROR: engine bundle $SONDER_ENGINE_ROOT cannot be verified: no host or venv Python was found to check it." >&2
    echo "[sonder] Install Python or set SONDER_PYTHON to a trusted interpreter. To run the bundle unverified, set SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED=1." >&2
    sonder_verify_rc=4
  fi
elif [ -n "$SONDER_ENGINE_ROOT" ]; then
  # The verifier prints the bundle's verification token only after every file
  # hashed clean. Child processes reuse it instead of hashing the bundle again.
  if [ -n "${SONDER_ENGINE_BUNDLE_PUBLIC_KEY:-}" ]; then
    sonder_verify_token=$("$sonder_host_python" -I -B "$SONDER_RUNTIME_ROOT/runtime/engine_bundle.py" \
      --verify "$SONDER_ENGINE_ROOT" --public-key "$SONDER_ENGINE_BUNDLE_PUBLIC_KEY" \
      --print-token) || sonder_verify_rc=$?
  else
    sonder_verify_token=$("$sonder_host_python" -I -S -B "$SONDER_RUNTIME_ROOT/runtime/engine_bundle.py" \
      --verify "$SONDER_ENGINE_ROOT" --print-token) || sonder_verify_rc=$?
  fi
  case "$sonder_verify_token" in
    v1:*) ;;
    *) [ "$sonder_verify_rc" -ne 0 ] || sonder_verify_rc=4 ;;
  esac
  if [ "$sonder_verify_rc" -eq 0 ]; then
    SONDER_ENGINE_BUNDLE_VERIFIED=$sonder_verify_token
    export SONDER_ENGINE_BUNDLE_VERIFIED
  fi
  if [ "$sonder_verify_rc" -ne 0 ]; then
    echo "[sonder] ERROR: engine bundle failed integrity verification: $SONDER_ENGINE_ROOT" >&2
  fi
fi
if [ "$sonder_verify_rc" -ne 0 ]; then
  SONDER_ENGINE_ROOT=""
  SONDER_PYTHON=""
  SONDER_OLLAMA_EXE=""
  unset sonder_platform sonder_arch sonder_identity sonder_configured_python sonder_host_python sonder_verify_rc sonder_verify_token candidate
  unset sonder_native_home sonder_legacy_home
  return 4 2>/dev/null || exit 4
fi

SONDER_PYTHON=$sonder_configured_python
if [ -z "$SONDER_PYTHON" ] && [ -n "$SONDER_ENGINE_ROOT" ]; then
  for candidate in \
    "$SONDER_ENGINE_ROOT/runtime/python/bin/python3" \
    "$SONDER_ENGINE_ROOT/runtime/python/python3" \
    "$SONDER_ENGINE_ROOT/runtime/python/bin/python" \
    "$SONDER_ENGINE_ROOT/runtime/python/python"; do
    if [ -x "$candidate" ]; then
      SONDER_PYTHON=$candidate
      # The bundle is sealed exactly. scripts/assemble_engine_bundle.py seals
      # hash-checked bytecode for every module it ships, so no interpreter,
      # including `python -I` children that ignore this variable, writes any.
      # The variable stays as a second guard for non-isolated children.
      PYTHONDONTWRITEBYTECODE=1
      export PYTHONDONTWRITEBYTECODE
      break
    fi
  done
fi
if [ -z "$SONDER_PYTHON" ]; then
  SONDER_PYTHON=$sonder_host_python
fi

if [ -n "$SONDER_ENGINE_ROOT" ] && [ -x "$SONDER_ENGINE_ROOT/runtime/ollama/ollama" ]; then
  SONDER_OLLAMA_EXE="$SONDER_ENGINE_ROOT/runtime/ollama/ollama"
  PATH="$SONDER_ENGINE_ROOT/runtime/ollama:$PATH"
  OLLAMA_MODELS=${OLLAMA_MODELS:-$SONDER_HOME/ollama-models}
  OLLAMA_NO_CLOUD=1
else
  SONDER_OLLAMA_EXE=${SONDER_OLLAMA_EXE:-$(command -v ollama 2>/dev/null || true)}
fi

export SONDER_RUNTIME_ROOT SONDER_HOME SONDER_ENGINE_ROOT
export SONDER_PYTHON SONDER_OLLAMA_EXE OLLAMA_MODELS OLLAMA_NO_CLOUD PATH
unset sonder_platform sonder_arch sonder_identity sonder_configured_python sonder_host_python sonder_verify_rc sonder_verify_token candidate
unset sonder_native_home sonder_legacy_home

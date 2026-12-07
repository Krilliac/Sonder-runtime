#!/usr/bin/env bash
# deploy_sonder.sh — provision Sonder Runtime's local Ollama inference alias on
# this Ubuntu box and optionally host the OpenAI-compatible runtime service.
#
# Inference alias only (default):  bash deploy_sonder.sh
# Alias + loopback runtime service: bash deploy_sonder.sh --serve
# Runtime service only (repo already cloned + alias already provisioned):
#                             bash deploy_sonder.sh --serve-only
#
# Run ON THE SERVER (as root). --serve/--serve-only expect this script to be
# sitting inside a checkout of the Sonder Runtime repo (they set up a venv and a
# systemd unit next to it) — clone the repo first if you haven't:
#   git clone https://github.com/Krilliac/Sonder-runtime.git && cd Sonder-runtime
#
# Env vars for the local-service section:
#   SONDER_API_KEY                 API key clients must send (auto-generated if unset)
#   SONDER_PORT                    port to bind (default 11435, integer 1..65535)
#   SONDER_OLLAMA_INSTALLER_SHA256 required 64-hex SHA-256 to install Ollama if missing
#   SONDER_REQUIRE_HASHES          set to 1 to require requirements-runtime.lock
# Performance knobs used by local Ollama requests:
#   SONDER_NUM_THREAD CPU threads per local model request (default: nproc)
#   SONDER_NUM_GPU    GPU layers to offload (default: 999/all, use 0 for CPU)
#   SONDER_NUM_BATCH  inference batch size (default: 512)
set -euo pipefail

validate_int_range() {
  local name="$1" val="$2" min="$3" max="$4"
  case "$val" in
    ""|*[!0123456789]*)
      echo "ERROR: $name must be an integer in $min..$max" >&2
      return 2
      ;;
  esac
  if [ "${#val}" -gt 9 ]; then
    echo "ERROR: $name must be an integer in $min..$max" >&2
    return 2
  fi
  if [ "$((10#$val))" -lt "$min" ] || [ "$((10#$val))" -gt "$max" ]; then
    echo "ERROR: $name must be an integer in $min..$max" >&2
    return 2
  fi
}

validate_deploy_env() {
  validate_int_range "SONDER_PORT" "${SONDER_PORT:-11435}" 1 65535
  validate_int_range "SONDER_NUM_THREAD" "${SONDER_NUM_THREAD:-4}" 1 4096
  validate_int_range "SONDER_NUM_GPU" "${SONDER_NUM_GPU:-999}" 0 9999
  validate_int_range "SONDER_NUM_BATCH" "${SONDER_NUM_BATCH:-512}" 1 65536
  case "${OLLAMA_FLASH_ATTENTION:-1}" in
    0|1) ;;
    *)
      echo "ERROR: OLLAMA_FLASH_ATTENTION must be 0 or 1" >&2
      return 2
      ;;
  esac
  if [ -n "${SONDER_API_KEY:-}" ]; then
    case "$SONDER_API_KEY" in
      *[!A-Za-z0-9._~+/=-]*)
        echo "ERROR: SONDER_API_KEY contains unsupported characters" >&2
        return 2
        ;;
    esac
  fi
}

install_ollama_verified() {
  local expected_sha="${SONDER_OLLAMA_INSTALLER_SHA256:-}"
  case "$expected_sha" in
    ""|*[!0-9A-Fa-f]*)
      echo "ERROR: ollama is not installed. Install it via your OS package manager or inspect https://ollama.com/install.sh and re-run with SONDER_OLLAMA_INSTALLER_SHA256=<64-hex-sha256>." >&2
      return 1
      ;;
  esac
  if [ "${#expected_sha}" -ne 64 ]; then
    echo "ERROR: SONDER_OLLAMA_INSTALLER_SHA256 must be a 64-character hex SHA-256 digest." >&2
    return 1
  fi
  expected_sha="$(printf '%s' "$expected_sha" | tr 'A-F' 'a-f')"
  local installer actual_sha rc=0
  installer="$(mktemp)"
  chmod 0600 "$installer"
  if ! curl -fsSL https://ollama.com/install.sh -o "$installer"; then
    rm -f "$installer"
    return 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    actual_sha="$(sha256sum "$installer" | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    actual_sha="$(shasum -a 256 "$installer" | awk '{print $1}')"
  else
    echo "ERROR: sha256sum or shasum is required to verify the Ollama installer" >&2
    rm -f "$installer"
    return 1
  fi
  actual_sha="$(printf '%s' "$actual_sha" | tr 'A-F' 'a-f')"
  if [ "$actual_sha" != "$expected_sha" ]; then
    echo "ERROR: Ollama installer SHA-256 mismatch (expected $expected_sha, got $actual_sha)" >&2
    rm -f "$installer"
    return 1
  fi
  sh "$installer" || rc=$?
  rm -f "$installer"
  return "$rc"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required for the fail-closed Ollama endpoint preflight" >&2
  exit 1
fi
PREFLIGHT_RUNNER=()
if [ "$(id -u)" -eq 0 ]; then
  PREFLIGHT_USER=""
  SCRIPT_OWNER="$(stat -c '%U' "$SCRIPT_DIR" 2>/dev/null || echo "")"
  if [ "$SCRIPT_OWNER" = "root" ]; then
    # A root-owned checkout is already trusted at root level (and is often
    # unreadable to other users, e.g. under /root), so run the isolated
    # preflight as root instead of dropping privileges.
    PREFLIGHT_USER=""
  elif [ -n "$SCRIPT_OWNER" ] && [ "$SCRIPT_OWNER" != "UNKNOWN" ] && id "$SCRIPT_OWNER" >/dev/null 2>&1; then
    PREFLIGHT_USER="$SCRIPT_OWNER"
  elif id sonder >/dev/null 2>&1; then
    PREFLIGHT_USER="sonder"
  elif id nobody >/dev/null 2>&1; then
    PREFLIGHT_USER="nobody"
  fi
  if [ -n "$PREFLIGHT_USER" ]; then
    if command -v sudo >/dev/null 2>&1; then
      PREFLIGHT_RUNNER=(sudo -u "$PREFLIGHT_USER" --)
    elif command -v runuser >/dev/null 2>&1; then
      PREFLIGHT_RUNNER=(runuser -u "$PREFLIGHT_USER" --)
    else
      echo "ERROR: sudo or runuser is required to drop root privileges for preflight" >&2
      exit 1
    fi
  fi
fi
CLIENT_OLLAMA_HOST="$(cd / && ${PREFLIGHT_RUNNER[@]+"${PREFLIGHT_RUNNER[@]}"} env PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 PYTHONPATH="$SCRIPT_DIR" python3 -c 'from sonder_runtime.adapters.inference import ollama_endpoint; print(ollama_endpoint.configured_origin(allow_remote=False))')"

export SONDER_NUM_THREAD="${SONDER_NUM_THREAD:-$(nproc 2>/dev/null || echo 4)}"
export SONDER_NUM_GPU="${SONDER_NUM_GPU:-999}"
export SONDER_NUM_BATCH="${SONDER_NUM_BATCH:-512}"
export OLLAMA_FLASH_ATTENTION="${OLLAMA_FLASH_ATTENTION:-1}"
validate_deploy_env

SERVE=0
MODEL_STEP=1
for arg in "$@"; do
  case "$arg" in
    --serve)      SERVE=1 ;;
    --serve-only) SERVE=1; MODEL_STEP=0 ;;
    *) echo "unknown flag: $arg (expected --serve or --serve-only)" >&2; exit 1 ;;
  esac
done

if [ "$MODEL_STEP" -eq 1 ]; then

echo "== 1/4 Ollama =="
if ! command -v ollama >/dev/null 2>&1; then
  install_ollama_verified
fi
# make sure the server is up
(systemctl start ollama 2>/dev/null || (nohup ollama serve >/var/log/ollama.log 2>&1 &)) || true
sleep 3

echo "== 2/4 pick model by RAM =="
RAM_GB=$(free -g | awk '/Mem:/{print $2}')
if   [ "${RAM_GB:-0}" -ge 8 ]; then BASE="qwen2.5-coder:7b"
elif [ "${RAM_GB:-0}" -ge 4 ]; then BASE="qwen2.5-coder:3b"
else                                BASE="qwen2.5-coder:1.5b"
fi
echo "detected ${RAM_GB}GB RAM -> base model: $BASE"

echo "== 3/4 pull models (this downloads a few GB) =="
OLLAMA_HOST="$CLIENT_OLLAMA_HOST" ollama pull "$BASE"
OLLAMA_HOST="$CLIENT_OLLAMA_HOST" ollama pull nomic-embed-text

echo "== 4/4 create the stable sonder:latest Ollama alias =="
MF="$(mktemp)"
cat > "$MF" <<EOF
FROM $BASE
PARAMETER temperature 0.2
SYSTEM """You are the local language model operating inside Sonder Runtime. Sonder Runtime is the host orchestration software, not a foundation model or a set of weights. When the runtime invokes you, it may supply grounded lessons, memory, guarded tools, and policy; use only capabilities explicitly exposed for the current request. When invoked directly through Ollama, you provide local inference without those runtime capabilities.

Be direct, honest, and concrete. Never fabricate capabilities, tools, results, or configuration. Do not expose hidden chain-of-thought; report observable actions and evidence. Prefer correct, working code and keep answers concise."""
EOF
OLLAMA_HOST="$CLIENT_OLLAMA_HOST" ollama create sonder -f "$MF"
rm -f "$MF"

echo ""
echo "DONE. The sonder:latest Ollama rollback alias is ready on this box."
echo "  Direct alias (bypasses runtime memory/tools): ollama run sonder"
echo "  Direct Ollama API (also bypasses the runtime): curl http://127.0.0.1:11434/api/chat -d '{\"model\":\"sonder\",\"messages\":[{\"role\":\"user\",\"content\":\"hello\"}],\"stream\":false}'"
echo ""
if [ "$SERVE" -eq 0 ]; then
  echo "NEXT (Sonder Runtime): copy the repository here and run its"
  echo "server/REPL/proxy — the runtime adds retrieval, capture, /train, trace, and the"
  echo "OpenAI-compatible proxy. Re-run this script with --serve to install a"
  echo "loopback-only development service. For remote access, use the hardened"
  echo "packaging/install_sonder.sh path plus a TLS reverse proxy."
fi

fi  # MODEL_STEP

if [ "$SERVE" -eq 1 ]; then

echo ""
echo "== hosting: Sonder Runtime as a loopback-only development service =="

# This script must live inside the cloned repo (it stages the packaged runtime
# module into a root-owned 0755 directory so the unprivileged sonder service
# never executes code out of a user-writable checkout).
if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: --serve and --serve-only must run as root" >&2
  exit 1
fi
SOURCE_DIR="$SCRIPT_DIR"
if [ ! -f "$SOURCE_DIR/sonder_runtime/interfaces/http/serve.py" ] || \
   [ ! -f "$SOURCE_DIR/requirements-runtime.txt" ]; then
  echo "ERROR: packaged HTTP adapter not found under $SOURCE_DIR/sonder_runtime." >&2
  echo "  --serve expects this script to be run from inside a checkout of" >&2
  echo "  https://github.com/Krilliac/Sonder-runtime — clone it first:" >&2
  echo "    git clone https://github.com/Krilliac/Sonder-runtime.git && cd Sonder-runtime && sudo bash deploy_sonder.sh --serve" >&2
  exit 1
fi

echo "-- installing Python3 + venv + pip --"
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -y
  apt-get install -y python3 python3-venv python3-pip
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y python3 python3-pip
elif command -v yum >/dev/null 2>&1; then
  yum install -y python3 python3-pip
else
  echo "no supported package manager found (apt/dnf/yum) — install python3/venv/pip manually" >&2
  exit 1
fi

echo "-- creating dedicated sonder service user and root-owned deploy directory --"
id sonder >/dev/null 2>&1 || useradd --system --home /var/lib/sonder --shell /usr/sbin/nologin sonder
install -d -o sonder -g sonder -m 0700 /var/lib/sonder /var/log/sonder
install -d -o root -g root -m 0755 /opt/sonder /etc/sonder

CLONE_DIR="/opt/sonder/local-dev"
if [ -L "$CLONE_DIR" ]; then
  echo "ERROR: refusing to deploy into symlink $CLONE_DIR" >&2
  exit 1
fi

STAGE_DIR=""
PIP_TMP=""
UNIT_TMP=""
cleanup_serve_tmp() {
  if [ -n "${STAGE_DIR:-}" ] && [ -d "$STAGE_DIR" ]; then
    rm -r -- "$STAGE_DIR"
  fi
  if [ -n "${PIP_TMP:-}" ] && [ -d "$PIP_TMP" ]; then
    rm -r -- "$PIP_TMP"
  fi
  if [ -n "${UNIT_TMP:-}" ] && [ -f "$UNIT_TMP" ]; then
    rm -f -- "$UNIT_TMP"
  fi
}
trap cleanup_serve_tmp EXIT

umask 022
STAGE_DIR="$(mktemp -d /opt/sonder/.local-dev.stage-XXXXXX)"
chmod 0755 "$STAGE_DIR"
(cd / && python3 -I -S - "$SOURCE_DIR" "$STAGE_DIR" <<'PY'
import os
import shutil
import stat
import sys
from pathlib import Path

src = Path(sys.argv[1]).resolve(strict=True)
dst = Path(sys.argv[2]).resolve(strict=True)

ALLOWED_DIRS = ("sonder_runtime", "runtime", "migrations", "prompts", "scripts", "seed")
ALLOWED_FILES = ("requirements-runtime.txt", "requirements-runtime.lock", "LICENSE", "sonder_build.json")
FORBIDDEN_NAMES = frozenset({
    "emotion_vectors.json", "file_roots.local", "generated_tasks.jsonl",
    "lessons.jsonl", "memory.db", "memory.db-shm", "memory.db-wal",
    "permissions.json", "system_profile.md", "workflows.json",
    "sitecustomize.py", "usercustomize.py",
})

def _copy_regular(src_file: Path, dst_file: Path) -> None:
    if src_file.is_symlink():
        raise ValueError(f"refusing symlink in source tree: {src_file}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(src_file, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing non-regular file in source tree: {src_file}")
        incoming = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    with incoming, dst_file.open("wb") as outgoing:
        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
    os.chmod(dst_file, 0o644)

for name in ALLOWED_FILES:
    candidate = src / name
    if candidate.exists() or candidate.is_symlink():
        _copy_regular(candidate, dst / name)

for dirname in ALLOWED_DIRS:
    base = src / dirname
    if not base.exists():
        continue
    if base.is_symlink() or not base.is_dir():
        raise ValueError(f"refusing unsafe source directory: {base}")
    for root, dirs, files in os.walk(base, followlinks=False):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__" and not (root_path / d).is_symlink()]
        for fname in files:
            low = fname.lower()
            if fname.startswith(".") or low in FORBIDDEN_NAMES or low.startswith("modelfile.") or low.endswith((".db", ".db-wal", ".db-shm", ".local", ".env", ".pth")):
                continue
            rel = (root_path / fname).relative_to(src)
            _copy_regular(root_path / fname, dst / rel)
PY
)
OLD_DEPLOY=""
if [ -e "$CLONE_DIR" ]; then
  OLD_DEPLOY="/opt/sonder/.local-dev.old-$$"
  mv "$CLONE_DIR" "$OLD_DEPLOY"
fi
mv "$STAGE_DIR" "$CLONE_DIR"
STAGE_DIR=""
if [ -n "$OLD_DEPLOY" ] && [ -d "$OLD_DEPLOY" ]; then
  rm -r -- "$OLD_DEPLOY"
fi
chown -R root:root "$CLONE_DIR"
chmod -R a+rX,go-w "$CLONE_DIR"
chmod 0755 "$CLONE_DIR"

echo "-- creating venv in $CLONE_DIR/venv --"
python3 -m venv "$CLONE_DIR/venv"
VENV_PY="$CLONE_DIR/venv/bin/python"
PIP_TMP="$(mktemp -d)"
chown sonder:sonder "$PIP_TMP"
chmod 0700 "$PIP_TMP"
chown -R sonder:sonder "$CLONE_DIR/venv"
PIP_RUNNER=(sudo -u sonder -- env -i "PATH=$PATH" "HOME=$PIP_TMP" "TMPDIR=$PIP_TMP" PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 PIP_DISABLE_PIP_VERSION_CHECK=1)
LOCK_FILE="$CLONE_DIR/requirements-runtime.lock"
if [ -f "$LOCK_FILE" ]; then
  ${PIP_RUNNER[@]+"${PIP_RUNNER[@]}"} "$VENV_PY" -I -m pip install --require-hashes -r "$LOCK_FILE"
elif [ "${SONDER_REQUIRE_HASHES:-0}" = "1" ]; then
  echo "SONDER_REQUIRE_HASHES=1 requires $LOCK_FILE, but it is missing" >&2
  exit 1
else
  ${PIP_RUNNER[@]+"${PIP_RUNNER[@]}"} "$VENV_PY" -I -m pip install -r "$CLONE_DIR/requirements-runtime.txt"
fi
chown -R root:root "$CLONE_DIR/venv"
chmod -R a+rX,go-w "$CLONE_DIR/venv"
rm -r -- "$PIP_TMP"
PIP_TMP=""
(cd /; sudo -u sonder -- env -i "PATH=$PATH" PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 "$VENV_PY" -m pip check)
(cd /; sudo -u sonder -- env -i "PATH=$PATH" PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 "$VENV_PY" -c "from mcp.server.mcpserver import MCPServer; from mcp.server.mcpserver.tools import ToolManager")

echo "-- resolving API key --"
validate_deploy_env
KEY="${SONDER_API_KEY:-$(head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 32)}"
PORT="${SONDER_PORT:-11435}"

# Keep the bearer secret out of the world-readable systemd unit and run the
# service as the unprivileged `sonder` account out of the root-owned deploy
# directory. Loopback-only; production remote installs belong on
# packaging/install_sonder.sh and the TLS proxy.
(
  umask 077
  cat > /etc/sonder/sonder-local.env <<EOF
SONDER_API_KEY=$KEY
SONDER_NUM_THREAD=$SONDER_NUM_THREAD
SONDER_NUM_GPU=$SONDER_NUM_GPU
SONDER_NUM_BATCH=$SONDER_NUM_BATCH
OLLAMA_FLASH_ATTENTION=$OLLAMA_FLASH_ATTENTION
EOF
)
unset KEY
chown root:root /etc/sonder/sonder-local.env
chmod 0600 /etc/sonder/sonder-local.env

echo "-- writing systemd unit /etc/systemd/system/sonder.service --"
UNIT_TMP="$(mktemp)"
cat > "$UNIT_TMP" <<EOF
[Unit]
Description=Sonder Runtime OpenAI-compatible proxy
After=network-online.target ollama.service
Wants=network-online.target

[Service]
Type=simple
User=sonder
Group=sonder
WorkingDirectory=$CLONE_DIR
Environment=SONDER_HOST=127.0.0.1
Environment=SONDER_HOME=/var/lib/sonder
EnvironmentFile=/etc/sonder/sonder-local.env
ExecStart=$VENV_PY -m sonder_runtime serve $PORT
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/sonder /var/log/sonder

[Install]
WantedBy=multi-user.target
EOF
install -m 0644 -o root -g root "$UNIT_TMP" /etc/systemd/system/sonder.service
rm -f -- "$UNIT_TMP"
UNIT_TMP=""

systemctl daemon-reload
systemctl enable --now sonder

echo ""
echo "DONE. Sonder Runtime is running on loopback only."
echo "  Local URL:   http://127.0.0.1:${PORT}/v1"
# Never echo the bearer secret: stdout ends up in terminal scrollback and
# captured install logs. Point at the root-only file that holds it instead.
echo "  API key:     stored in /etc/sonder/sonder-local.env (root-only, 0600)"
echo "               read it with: sudo grep '^SONDER_API_KEY=' /etc/sonder/sonder-local.env"
echo ""
echo "  Do not open or port-forward ${PORT}. For remote clients, install the"
echo "  server-private profile and terminate TLS at the reference reverse proxy:"
echo "  docs/runbooks/install-server-private.md"
echo "  docs/runbooks/secure-remote-access.md"
echo ""
echo "  Manage:  systemctl status sonder | journalctl -u sonder -f"

fi  # SERVE

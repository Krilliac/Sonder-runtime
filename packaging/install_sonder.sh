#!/usr/bin/env bash
# Production installer for the server-private profile (SPEC-2 WP8).
#
# Unlike deploy_sonder.sh --serve, this installer:
#   - never binds publicly and never advertises a plaintext URL,
#   - never prints the API key,
#   - installs into an immutable versioned release directory,
#   - keeps secrets and state outside the release tree,
#   - installs a dedicated OS identity and hardened systemd units.
#
# Build the audited payload as an unprivileged user first:
#   python3 scripts/package_local_system.py --out dist/local-system
# Then install only that manifest-verified payload:
#   sudo packaging/install_sonder.sh --package-source dist/local-system \
#       [--version-tag <tag>]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PACKAGE_SOURCE="$SCRIPT_DIR/../dist/local-system"
VERSION_TAG=""
MANIFEST_PUBKEY="${SONDER_PACKAGE_PUBKEY:-}"
MANIFEST_SIG="${SONDER_PACKAGE_SIG:-}"
MANIFEST_SHA256="${SONDER_PACKAGE_MANIFEST_SHA256:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --package-source|--source)
      [ $# -ge 2 ] || { echo "missing value for $1" >&2; exit 2; }
      PACKAGE_SOURCE="$2"; shift 2 ;;
    --version-tag)
      [ $# -ge 2 ] || { echo "missing value for $1" >&2; exit 2; }
      VERSION_TAG="$2"; shift 2 ;;
    --manifest-pubkey)
      [ $# -ge 2 ] || { echo "missing value for $1" >&2; exit 2; }
      MANIFEST_PUBKEY="$2"; shift 2 ;;
    --manifest-sig)
      [ $# -ge 2 ] || { echo "missing value for $1" >&2; exit 2; }
      MANIFEST_SIG="$2"; shift 2 ;;
    --manifest-sha256)
      [ $# -ge 2 ] || { echo "missing value for $1" >&2; exit 2; }
      MANIFEST_SHA256="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "this installer must run as root" >&2
  exit 1
fi
PACKAGE_SOURCE="$(cd "$PACKAGE_SOURCE" 2>/dev/null && pwd)" || {
  echo "package source does not exist: $PACKAGE_SOURCE" >&2
  echo "build it first: python3 scripts/package_local_system.py --out dist/local-system" >&2
  exit 1
}
if [ ! -f "$PACKAGE_SOURCE/PACKAGE-MANIFEST.json" ] || \
   [ ! -f "$PACKAGE_SOURCE/scripts/package_local_system.py" ]; then
  echo "--package-source must name an audited local-system package, not a checkout" >&2
  echo "build it first: python3 scripts/package_local_system.py --out dist/local-system" >&2
  exit 1
fi
if [ -z "$VERSION_TAG" ]; then
  VERSION_TAG="$(date -u +%Y%m%dT%H%M%SZ)"
fi
case "$VERSION_TAG" in
  [A-Za-z0-9]*) ;;
  *)
    echo "invalid --version-tag: use 1-64 letters, digits, dots, underscores, or hyphens" >&2
    exit 2
    ;;
esac
case "$VERSION_TAG" in
  *[!A-Za-z0-9._-]*)
    echo "invalid --version-tag: use 1-64 letters, digits, dots, underscores, or hyphens" >&2
    exit 2
    ;;
esac
if [ "${#VERSION_TAG}" -gt 64 ]; then
  echo "invalid --version-tag: use 1-64 letters, digits, dots, underscores, or hyphens" >&2
  exit 2
fi

RELEASE_DIR="/opt/sonder/releases/$VERSION_TAG"
# The release is built at its FINAL path: a virtualenv bakes its own location
# into script shebangs and pyvenv.cfg, so building elsewhere and renaming
# would leave a venv whose console scripts point at a deleted directory.
# Until the release is committed (preflight passed and `current` flipped) an
# EXIT trap removes the half-built tree, so a failed run never leaves a
# partial release or a staging directory behind.
RELEASE_CREATED=0
RELEASE_COMMITTED=0
PIP_TMP=""
cleanup_release() {
  if [ -n "${PIP_TMP:-}" ] && [ -d "$PIP_TMP" ]; then
    rm -r -- "$PIP_TMP"
  fi
  if [ "$RELEASE_CREATED" -eq 1 ] && [ "$RELEASE_COMMITTED" -eq 0 ]; then
    echo "install failed; removing incomplete release $RELEASE_DIR" >&2
    rm -r -- "$RELEASE_DIR"
  fi
}
trap cleanup_release EXIT
echo "installing release $VERSION_TAG"

# 1. Service identity and directories.
id sonder >/dev/null 2>&1 || useradd --system --home /var/lib/sonder --shell /usr/sbin/nologin sonder
install -d -o sonder -g sonder -m 0700 /var/lib/sonder /var/log/sonder /var/backups/sonder
install -d -o sonder -g sonder -m 0750 /srv/sonder/workspaces
install -d -m 0755 /etc/sonder /opt/sonder/releases

# 2. Immutable versioned release with its own virtualenv.
umask 022
if [ -e "$RELEASE_DIR" ]; then
  echo "release $RELEASE_DIR already exists; refusing to overwrite in place" >&2
  exit 1
fi
mkdir "$RELEASE_DIR"
chmod 0755 "$RELEASE_DIR"
RELEASE_CREATED=1

# Verify and copy only files listed in PACKAGE-MANIFEST.json, using the
# installer's OWN verifier (the tree this script ships in), never the copy
# inside --package-source: importing the package's module would execute its
# code as root before a single byte had been checked.  `python3 -I` ignores
# PYTHONPATH and user site-packages and running from / keeps the working
# directory off sys.path, so nothing in the package can shadow the verifier.
# Each file is authenticated against TRUSTED_ROOT (or an operator-supplied
# Ed25519 public key / pinned manifest SHA-256) and hashed in a single copy
# pass, so an unprivileged package builder cannot tamper with payloads,
# requirements, or systemd units.
TRUSTED_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
verify_and_stage_payload() {
  local trusted_root="$1" package_source="$2" staging="$3"
  local manifest_pubkey="${4:-}" manifest_sig="${5:-}" manifest_sha256="${6:-}"
  if [ ! -f "$trusted_root/scripts/package_local_system.py" ]; then
    echo "installer verifier missing: $trusted_root/scripts/package_local_system.py" >&2
    return 1
  fi
  (cd / && python3 -I - "$trusted_root" "$package_source" "$staging" "$manifest_pubkey" "$manifest_sig" "$manifest_sha256" <<'PY'
import importlib.util
import sys
from pathlib import Path

trusted_root, package_source, staging = (Path(arg) for arg in sys.argv[1:4])
manifest_pubkey = Path(sys.argv[4]) if sys.argv[4] else None
manifest_sig = Path(sys.argv[5]) if sys.argv[5] else None
manifest_sha256 = sys.argv[6] or None
verifier_path = trusted_root / "scripts" / "package_local_system.py"
spec = importlib.util.spec_from_file_location("sonder_package_verifier", verifier_path)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)
verifier.copy_verified_payload(
    package_source,
    staging,
    trusted_root=trusted_root,
    manifest_pubkey=manifest_pubkey,
    manifest_sig=manifest_sig,
    manifest_sha256=manifest_sha256,
)
PY
  )
}
verify_and_stage_payload "$TRUSTED_ROOT" "$PACKAGE_SOURCE" "$RELEASE_DIR" \
  "${MANIFEST_PUBKEY:-}" "${MANIFEST_SIG:-}" "${MANIFEST_SHA256:-}"
python3 -m venv "$RELEASE_DIR/venv"
# Use the venv's bundled pip rather than fetching an unpinned pip upgrade as root.
# Run dependency installation as the unprivileged `sonder` account inside an
# isolated environment, then transfer the virtualenv back to root:root so the
# published release is immutable to the runtime user.
# Prefer hash-locked requirements-runtime.lock when present alongside
# requirements-runtime.txt; fail closed when SONDER_REQUIRE_HASHES=1 is set and
# the lockfile is absent.
PIP_TMP="$(mktemp -d)"
chown sonder:sonder "$PIP_TMP"
chmod 0700 "$PIP_TMP"
chown -R sonder:sonder "$RELEASE_DIR/venv"
PIP_RUNNER=(sudo -u sonder -- env -i "PATH=$PATH" "HOME=$PIP_TMP" "TMPDIR=$PIP_TMP" PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 PIP_DISABLE_PIP_VERSION_CHECK=1)
LOCK_FILE="$RELEASE_DIR/requirements-runtime.lock"
if [ -f "$LOCK_FILE" ]; then
  ${PIP_RUNNER[@]+"${PIP_RUNNER[@]}"} "$RELEASE_DIR/venv/bin/python" -I -m pip install --quiet --require-hashes -r "$LOCK_FILE"
elif [ "${SONDER_REQUIRE_HASHES:-0}" = "1" ]; then
  echo "SONDER_REQUIRE_HASHES=1 requires $LOCK_FILE, but it is missing" >&2
  exit 1
else
  ${PIP_RUNNER[@]+"${PIP_RUNNER[@]}"} "$RELEASE_DIR/venv/bin/python" -I -m pip install --quiet -r "$RELEASE_DIR/requirements-runtime.txt"
fi
chown -R root:root "$RELEASE_DIR/venv"
chmod -R a+rX,go-w "$RELEASE_DIR/venv"
rm -r -- "$PIP_TMP"
PIP_TMP=""
# Refuse an inconsistent resolution before the release becomes current, and
# record exactly what was installed next to the release for audit and reproduction.
(cd /; sudo -u sonder -- env -i "PATH=$PATH" PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 "$RELEASE_DIR/venv/bin/python" -m pip check)
(cd /; sudo -u sonder -- env -i "PATH=$PATH" PYTHONSAFEPATH=1 PYTHONNOUSERSITE=1 "$RELEASE_DIR/venv/bin/python" -m pip freeze --all) > "$RELEASE_DIR/INSTALLED-REQUIREMENTS.txt"
chmod 0644 "$RELEASE_DIR/INSTALLED-REQUIREMENTS.txt"

# 3. Configuration and secrets (secrets file mode 0600, key never printed).
if [ ! -f /etc/sonder/sonder.toml ]; then
  install -m 0644 "$RELEASE_DIR/packaging/sonder.toml.example" /etc/sonder/sonder.toml
  echo "wrote /etc/sonder/sonder.toml — review before first start"
fi
if [ ! -f /etc/sonder/sonder.env ]; then
  (
    umask 077
    KEY="$(cd / && python3 -I -S -c 'import secrets; print(secrets.token_urlsafe(32))')"
    AUTH="$(cd / && python3 -I -S -c 'import secrets; print(secrets.token_urlsafe(32))')"
    cat > /etc/sonder/sonder.env <<EOF
SONDER_API_KEY=$KEY
SONDER_AUTH_SECRET=$AUTH
EOF
    unset KEY AUTH
  )
  echo "generated secrets in /etc/sonder/sonder.env (keys are not printed)"
fi
# Owner sonder, mode 0600: the configuration loader refuses a secrets file
# with any group/world access, so the mode must stay 0600.  systemd reads
# EnvironmentFile as root regardless of owner, while the documented
# `sudo -u sonder ... --secrets` commands (and the preflight below) need to
# own it.  Applied on every run so an existing root:root file from an older
# install is repaired too.
chown sonder:sonder /etc/sonder/sonder.env
chmod 0600 /etc/sonder/sonder.env

# 4. Preflight against the not-yet-current release: `current` and the units
# are only touched once it passes, so a failure leaves the previous install
# running and the EXIT trap removes this release.
# Run from the release directory: sonder_runtime is not installed into the venv,
# so `-m sonder_runtime` only resolves via the working directory (as the
# systemd units do with WorkingDirectory=/opt/sonder/current).
if ! (cd "$RELEASE_DIR" && sudo -u sonder "$RELEASE_DIR/venv/bin/python" -m sonder_runtime preflight \
    --config /etc/sonder/sonder.toml --secrets /etc/sonder/sonder.env --skip-ollama); then
  echo "preflight reported problems — fix them and re-run the installer; the previous release (if any) is still current" >&2
  exit 1
fi

# 5. Publish: flip `current`, then install the hardened units and timers.
ln -sfn "$RELEASE_DIR" /opt/sonder/current
RELEASE_COMMITTED=1
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder.service" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-backup.service" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-backup.timer" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-restore-smoke.service" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-restore-smoke.timer" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-runs.slice" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-run.socket" /etc/systemd/system/
install -m 0644 "$RELEASE_DIR/packaging/systemd/sonder-run@.service" /etc/systemd/system/
systemctl daemon-reload

cat <<'EOF'
Install complete.

Next steps:
  1. Review /etc/sonder/sonder.toml (loopback bind is the default and the
     only supported direct bind).
  2. Ensure Ollama is running, then: systemctl enable --now sonder
     For bounded code runs in their own root-owned cgroup (node and the JVM
     included): systemctl enable --now sonder-run.socket
  3. Enable backups: systemctl enable --now sonder-backup.timer sonder-restore-smoke.timer
  4. For remote access install a TLS reverse proxy; see
     packaging/reverse-proxy/nginx-sonder.conf and docs/runbooks/secure-remote-access.md.

The API key is in /etc/sonder/sonder.env — it is never printed or logged.
EOF

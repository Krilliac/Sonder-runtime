# Install: server-private profile

Target: self-hosted Linux server, single private owner, systemd.
Sonder binds loopback only; remote access goes through a TLS reverse proxy
([Secure remote access](secure-remote-access.md)). Facts below were checked
against the code on 2026-11-20 by reading it; the installer was not run on a
Linux host for this revision.

Prerequisites: Linux with systemd, `python3` with `venv`, root (`sudo`), a git
checkout of a reviewed tag or commit, internet access to PyPI for the
dependency install, and a Sonder Inference server (`sonder-infer`, the only
local inference engine; installed separately, see
[Provision models](#5-provision-models) and [sonder-inference.md](sonder-inference.md)).

## Directory layout

| Path | Owner / mode | Holds |
|---|---|---|
| `/opt/sonder/releases/<tag>/` | root | Immutable release and its own `venv/` |
| `/opt/sonder/current` | root | Symlink to the active release |
| `/etc/sonder/` | root, 0755 | `sonder.toml` (0644, no secrets), `sonder.env` (secrets) |
| `/var/lib/sonder/` | `sonder`, 0700 | State home (databases); also the `sonder` user's home |
| `/var/log/sonder/` | `sonder`, 0700 | Logs |
| `/var/backups/sonder/` | `sonder`, 0700 | Backups (`[backup].target`; not encrypted) |
| `/srv/sonder/workspaces/` | `sonder`, 0750 | The default `[state].workspace_roots` entry |

Source: `packaging/install_sonder.sh:65,84-87,184`.

## 1. Build the audited package

```bash
git clone https://github.com/Krilliac/Sonder-runtime.git
cd Sonder-runtime
git checkout <reviewed-tag-or-sha>
python3 scripts/package_local_system.py --out dist/local-system
```

Build as the unprivileged checkout owner. The packager includes only tracked,
allowlisted runtime files, privacy-scans them, and writes their sizes and
SHA-256 hashes to `PACKAGE-MANIFEST.json`.

## 2. Install the verified release

This runbook covers the initial source-checkout install. Install from a reviewed
tag or exact commit through the manifest-verified package path — never copy or
run production from a mutable developer checkout. SPEC-4 signed bundles are
the separate update/distribution path described in `publish-release.md`.

```bash
VERSION_TAG=$(git rev-parse --verify HEAD)
sudo packaging/install_sonder.sh \
  --package-source dist/local-system \
  --version-tag "$VERSION_TAG"
```

The installer validates the version tag before constructing root-owned paths,
verifies every manifest entry before copying it, ignores every unlisted file,
and refuses to overwrite an existing release. The release is built at its final
path and removed again if any step fails before the preflight passes;
`/opt/sonder/current` and the systemd units are only changed after it does. The
manifest verifier it runs is the one shipped beside `install_sonder.sh`
(started with `python3 -I`), never code from `--package-source`, so a
tampered package cannot execute anything as root before it is checked.

What the installer does, in order (`packaging/install_sonder.sh`, `set -euo
pipefail` at `:16`):

1. Creates the `sonder` system user and the directories above (`:84-87`).
2. Creates `/opt/sonder/releases/<tag>` (the release is built at its final
   path, because a virtualenv bakes its own location into its scripts) and
   registers an `EXIT` trap that removes it again on any failure before the
   release is committed (`:65-80,94-95`).
3. Copies the manifest-verified payload into it, builds the release
   virtualenv, runs `pip check` and writes `INSTALLED-REQUIREMENTS.txt`
   (`:126-144`).
4. Writes `/etc/sonder/sonder.toml` from `packaging/sonder.toml.example` if it
   is absent (`:147-150`), generates `/etc/sonder/sonder.env` if it is absent
   (`:151-161`) and sets it to `sonder:sonder`, mode 0600, on every run
   (`:168-169`).
5. Runs `preflight --skip-ollama` as `sonder` from the release directory
   (`:177-181`). A failure prints `preflight reported problems` and exits 1;
   the previous release, if any, stays current.
6. Only then flips `/opt/sonder/current` and marks the release committed
   (`:184-185`), copies the five systemd units and runs
   `systemctl daemon-reload` (`:186-191`).

It never starts or enables anything.

The release payload includes the files the installer needs from
`$RELEASE_DIR/packaging/`: `sonder.toml.example` and the systemd units under
`packaging/systemd/`. `sonder.env.example` ships too, as a reference only: the
installer generates `sonder.env` itself (`:151-161`). The packager's allow-list is
`_included()` in `scripts/package_local_system.py`. The installer copies
`sonder.toml.example` to `/etc/sonder/sonder.toml` only if that file is absent,
and installs the five units from `$RELEASE_DIR/packaging/systemd` after
`/opt/sonder/current` flips (`install_sonder.sh:147-149,184-190`). The installer
scripts themselves are not part of the payload; run them from the checkout.

A `dist/local-system` built before this fix has no `packaging/` directory and
cannot be installed: rebuild it with `scripts/package_local_system.py`. The
manifest verifier now lists the installer's `packaging/` files as required, so
it rejects such a package with `package manifest is missing required files`
before the release is built or `current` changes. The `sonder` user and the
directories from step 1 remain, and the EXIT trap removes the empty release
directory.

Other failure modes:

- `release ... already exists; refusing to overwrite in place`: pick a new
  `--version-tag`.
- `preflight reported problems` (installer exit 1, `:177-181`): fix what it
  names and rerun; the release is removed and the previous one stays current.
  The installer turns any non-zero preflight exit into 1; step 4 lists what the
  preflight itself returns.

### Dependency resolution (known gap)

`requirements-runtime.txt` pins only the top-level runtime releases
(`mcp`, `cryptography`, `pywin32` on Windows). Their transitive dependencies
are resolved from PyPI at install time, without hashes, so two installs of
the same tag can differ and may not match the set CI tested. There is no
lock generator in the repository yet, so no hashed lock is shipped. Until
one exists the installer:

- runs `pip check` and aborts before the release becomes current if the
  resolved set is inconsistent, and
- writes the exact resolved set to
  `/opt/sonder/releases/<tag>/INSTALLED-REQUIREMENTS.txt`.

Compare that file between installs (or against the CI run for the same
revision) before trusting a new host; install from an internal mirror or
wheelhouse if you need a byte-identical closure. (Re-checked 2026-11-20:
`install_sonder.sh:127-144`.)

## 3. Configuration and secrets

The installer leaves the
default loopback configuration in `/etc/sonder/sonder.toml` and generates
`/etc/sonder/sonder.env` with `SONDER_API_KEY` and `SONDER_AUTH_SECRET` (mode
0600, never printed; `install_sonder.sh:147-161`). Read the API key from that
file when configuring a client. Edit `/etc/sonder/sonder.toml` for the host.

Checklist before first start:

1. **Secrets ownership.** The installer creates `sonder.env` owned by
   `sonder:sonder`, mode 0600, and repairs an older root-owned file on every run
   (`install_sonder.sh:168-169`). Keep it that way: the loader rejects any
   group or world permission bit (so 0640 `root:sonder` is not a fix), and any
   command you run as `sonder` with `--secrets /etc/sonder/sonder.env` needs to
   read it. systemd reads it as root (`EnvironmentFile=`) regardless of owner.
   If you created or replaced the file yourself, restore it:

   ```bash
   sudo chown sonder:sonder /etc/sonder/sonder.env
   sudo chmod 0600 /etc/sonder/sonder.env
   ```

   The config loader checks only readability and mode, not ownership
   (`sonder_runtime/platform/config.py:2514-2540`). Trade-off: the service user
   owns its secrets file, but `ProtectSystem=strict`
   (`packaging/systemd/sonder.service:31`) keeps `/etc` read-only to the
   service process, so it cannot rewrite them at runtime.
2. **API key length.** This profile requires `SONDER_API_KEY` of at least 24
   characters (`config.py:128`, `:1990-1995`). The generated key is 43. To make
   your own: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
3. **Workspace roots.** Every `[state].workspace_roots` entry must exist and be
   writable by `sonder`, or preflight fails with
   `workspace_root:<path>` (`sonder_runtime/adapters/preflight.py:23-47`). The
   default `/srv/sonder/workspaces` is created by the installer; if you add
   roots, `sudo install -d -o sonder -g sonder -m 0750 <path>`.
4. **Optional first admin.** To create the first account over the network, add
   `SONDER_BOOTSTRAP_SECRET` (at least 16 characters, one-shot) to `sonder.env`;
   see the comments in `packaging/sonder.env.example` and
   (`admin_auth.py:19,75-76,216-229`). It works here only because systemd loads
   the file into the service environment.
5. **Provider variables** (`SONDER_MODEL_BACKEND`, per-tier
   `SONDER_*_PROVIDER`, ...) are read from the process environment, so put them
   in `sonder.env`, not `sonder.toml` (`adapters/provider_bindings.py:174`).

## 4. Validate before first start

```bash
sudo -u sonder /opt/sonder/current/venv/bin/python -m sonder_runtime preflight \
    --config /etc/sonder/sonder.toml --secrets /etc/sonder/sonder.env --skip-ollama
```

Expect exit 0. Not every check shows ok: on a fresh state home the
`schema:<store>` checks report `pending migrations` with ok false but not
required, which does not fail the run (`adapters/preflight.py:80-83`). A config
error such as `secrets file unreadable` makes the preflight exit 2
(`sonder_runtime/__main__.py:392-396`); a failed required check exits 1
(`:400`). Only `install_sonder.sh` collapses both into its own exit 1.
`--skip-ollama` is a legacy flag name that is kept: the preflight still probes
the configured inference server by default (`check_ollama=not args.skip_ollama`,
`sonder_runtime/__main__.py:422`), so it is passed here because no Sonder
Inference server is provisioned yet (next step, section 5; see
[sonder-inference.md](sonder-inference.md)). The service runs the full preflight
(with the inference probe) itself before it starts
(`packaging/systemd/sonder.service:21`). The unit still declares `After=network-online.target ollama.service`
(`packaging/systemd/sonder.service:11`) as a legacy leftover; the ordering has no
effect when Ollama is not installed.

A fresh state home is stamped at epoch 2 by `serve`, `migrate`, `repl` and
`mcp` before they create any store, so running `migrate` first is safe
(`_stamp_home_before_stores`, `sonder_runtime/__main__.py:1180-1206`; `serve`
stamps inline at `:1276-1283`). Only `smoke` skips the stamp: it creates the
operations store on an unstamped home and the next `serve` then refuses it with
`migration required before serve ... run migrate --adopt-epoch2` (`:1287`). Do
not run `smoke` on a fresh home before the first `serve`; if you did, follow
[the repair](install-workstation-local.md#fresh-state-home-and-the-epoch-2-gate).

## 5. Provision models

Sonder needs a running Sonder Inference server (`sonder-infer serve`, default
`http://127.0.0.1:11437`) with at least one model registered in its model store.
Local Ollama alias creation (`scripts/setup_alias.py`) is retired and exits 2.

1. Install and start `sonder-infer serve` on loopback port `11437` following
   [sonder-inference.md](sonder-inference.md) (and the Inference repository's
   `docs/SETUP.md`).
2. Unless you deliberately consent to a remote inference host, keep it on
   loopback: `[inference].url` / `SONDER_INFERENCE_BASE_URL` unset or
   `http://127.0.0.1:11437`. A non-loopback inference endpoint is blocked
   without remote consent (`SONDER_ALLOW_REMOTE_INFERENCE=1`, HTTPS, and
   `SONDER_INFERENCE_API_KEY`; `SONDER_ALLOW_REMOTE_OLLAMA` is a deprecated
   alias with a warning, `domain/ollama_policy.py`; applied in
   `adapters/inference/ollama_endpoint.py`).
3. Register your local GGUF models in Sonder Inference's model store (for
   example with `sonder-infer models import-ollama` or by starting
   `sonder-infer serve --model-dir <dir>`), and configure
   `SONDER_INFERENCE_MODEL` / `SONDER_INFERENCE_TIER_MODELS` (plus optional
   `SONDER_INFERENCE_EMBED_MODEL` when the server advertises `/v1/embeddings`)
   in `/etc/sonder/sonder.env`. Verify the served model catalog as the `sonder`
   user:

   ```bash
   curl -s http://127.0.0.1:11437/v1/models
   sudo -u sonder /opt/sonder/current/venv/bin/python -m sonder_runtime doctor \
       --config /etc/sonder/sonder.toml --secrets /etc/sonder/sonder.env
   ```

4. Check: `/v1/models` lists your configured model(s) and `doctor` reports
   `sonder_inference ok`. Then run the full preflight as in step 4; it must now
   pass.

Do not use `deploy_sonder.sh` for this profile: it is the separate
alias-and-loopback-service script (it writes `/etc/sonder/sonder-local.env`, not
the installer's layout). Its Ollama-endpoint import was repaired on main
(`deploy_sonder.sh:29`) and it no longer prints the API key, but this runbook's
layout, units and checks apply only to `install_sonder.sh`.

## 6. Enable the service (first start)

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now sonder
sudo systemctl status sonder --no-pager
sudo -u sonder /opt/sonder/current/venv/bin/python -m sonder_runtime status --json \
    --config /etc/sonder/sonder.toml --secrets /etc/sonder/sonder.env
```

The units must already be in `/etc/systemd/system` (the installer, or step 2's
manual unit copy); `daemon-reload` picks up any change. Expect
`active (running)` and a `status` document with no `config_errors`. If the
service fails, `journalctl -u sonder -n 50` shows the preflight or `serve`
message (a failed preflight blocks the listener). Check `/live` locally:
`curl -s http://127.0.0.1:11435/live` (`[server].port` default 11435).

## 7. Enable backup timers

```bash
sudo systemctl enable --now sonder-backup.timer sonder-restore-smoke.timer
```

Verify with `systemctl list-timers 'sonder-*'`. The backup unit runs daily with
`Persistent=true`. Create, verify, prune and restore commands, and how to
monitor backup health, are in [Backup and restore](backup-restore.md).
Backups are not encrypted: keep `/var/backups/sonder` mode 0700.

## 8. Remote access (optional)

Never expose the runtime port directly; keep `[server].host = "127.0.0.1"`.
Put a TLS reverse proxy (nginx or Caddy, with real certificates) in front,
following [Secure remote access](secure-remote-access.md); references are in
`packaging/reverse-proxy/`. Behind a proxy keep
`tls_terminated_by_proxy = true` and list the proxy's address in
`trusted_proxy_cidrs` so per-client rate limits see the real client address.

## 9. Host names and `421 HOST_NOT_ALLOWED`

Operator step: only a `local-open` listener (no API key, no accounts) refuses
a non-local `Host` name with `421`. This profile has an API key, so any
well-formed host name is accepted; unspecified IP literals (`0.0.0.0`,
`[::ffff:0.0.0.0]`) are still refused
(`sonder_runtime/interfaces/http/host_policy.py:203-232`).
If you ever run local-open behind a proxy that keeps the public `Host`, add the
name to `[server].allowed_hosts` (max 64) or `SONDER_ALLOWED_HOSTS`. The
rules, the response body and log line are in
[HTTP API & lifecycle](../wiki/05-http-api-and-lifecycle.md#host-names-and-421-host_not_allowed).

## 10. Uninstall

```bash
sudo packaging/uninstall_sonder.sh                       # keeps state
sudo packaging/uninstall_sonder.sh --purge-private-state # destroys state too
```

Run it from the checkout (the script lives in `packaging/`). By default it
disables and removes the five units and deletes `/opt/sonder`, and preserves
`/var/lib/sonder`, `/var/backups/sonder`, `/etc/sonder` and `/var/log/sonder`.
`--purge-private-state` additionally deletes all four of those and the `sonder`
user: databases, backups, secrets and logs are gone, with no prompt
(`packaging/uninstall_sonder.sh:11-37`). Take a backup copy elsewhere first. The
workspace directory `/srv/sonder/workspaces` is never removed.

## 11. Upgrades and rollback

Use the update procedure in [Upgrade and rollback](upgrade-rollback.md),
including its `update rollback --confirm` flow ([Rollback](upgrade-rollback.md#rollback)).
Only if you upgraded by running `install_sonder.sh` with a new `--version-tag`
(not through `update`) is the manual route available: repoint the symlink
(`sudo ln -sfn /opt/sonder/releases/<old-tag> /opt/sonder/current`, then
`sudo systemctl restart sonder`). The older release refuses a state home whose
schema the newer one advanced (preflight reports `future schema`,
`sonder_runtime/adapters/preflight.py:72-74`), so restore the pre-upgrade backup
as well ([Backup and restore](backup-restore.md)).

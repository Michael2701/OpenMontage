#!/usr/bin/env bash
# Install the OpenMontage production-control broker (ADR-0021). OWNER-RUN, needs root. Never run by an agent.
#
# What it does (each step is printed before it runs):
#   1. creates the system user `om-broker` (no login shell)
#   2. exports the COMMITTED OpenMontage tree (git archive of --ref) to a root-owned, read-only snapshot
#      $PREFIX/<commit>, with its own root-owned virtualenv; `current` points at it
#   3. installs the provider credentials the broker may use, readable only by om-broker:
#        $ENVFILE (provider API keys, from --env-from) and $BHOME/.kling (from --kling-from or a later
#        `sudo -u om-broker -H $PREFIX/node/bin/kling login`)
#   4. writes the root-owned machine policy /etc/openmontage/production-control.json
#   5. installs and starts the systemd unit om-broker.service
# What the owner must still do afterwards (printed at the end): remove the provider credentials from their own
# account (or the agent can still call providers directly), make sure sudo needs a password, run `doctor`.
#
# Usage: sudo scripts/production_control/install_broker.sh --om /path/to/OpenMontage [--ref HEAD]
#             [--env-from /path/to/OpenMontage/.env] [--kling-from ~owner/.kling] [--dry-run]
set -euo pipefail

OM="" REF="HEAD" ENV_FROM="" KLING_FROM="" DRY=0
PREFIX=/opt/openmontage-broker
STATE=/var/lib/om-broker
OUTBOX=/var/lib/om-broker-outbox
BHOME=/var/lib/om-broker-home
SOCKDIR=/run/om-broker
ANCHOR=/etc/filmcrewcodex/allowed_signers
POLICY=/etc/openmontage/production-control.json
UNIT=/etc/systemd/system/om-broker.service
ENVFILE=/etc/om-broker/provider.env

while [ $# -gt 0 ]; do
  case "$1" in
    --om) OM="$2"; shift 2;;
    --ref) REF="$2"; shift 2;;
    --env-from) ENV_FROM="$2"; shift 2;;
    --kling-from) KLING_FROM="$2"; shift 2;;
    --dry-run) DRY=1; shift;;
    *) echo "unknown argument $1" >&2; exit 2;;
  esac
done

run() { echo "+ $*"; [ "$DRY" = 1 ] || "$@"; }

[ -n "$OM" ] || { echo "--om is required" >&2; exit 2; }
[ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] || { echo "run as root (sudo)" >&2; exit 2; }
[ -f "$ANCHOR" ] || { echo "trust anchor $ANCHOR missing: install it first (FilmCrewCodex docs/INSTALL.md §3)" >&2; exit 2; }
if [ "$DRY" = 0 ] && [ "$(stat -c %u "$ANCHOR")" != 0 ]; then echo "$ANCHOR must be root-owned" >&2; exit 2; fi

# git on the (agent-writable) checkout runs as the invoking owner, never as root: repository config and attributes
# could otherwise run commands as root (security audit A, info 6). Review the commit you install (--ref).
GITUSER="${SUDO_USER:-}"
if [ "$DRY" = 0 ] && [ -z "$GITUSER" ]; then echo "run through sudo from the owner's account (SUDO_USER unset)" >&2; exit 2; fi
asowner() { if [ -n "$GITUSER" ]; then sudo -u "$GITUSER" "$@"; else "$@"; fi; }
GITSAFE=(git -c core.fsmonitor= -c core.hooksPath=/dev/null -c tar.umask=0022 -C "$OM")
COMMIT="$(asowner "${GITSAFE[@]}" rev-parse --verify "$REF^{commit}")"
SNAP="$PREFIX/$COMMIT"
echo "OpenMontage $COMMIT -> $SNAP"

id om-broker >/dev/null 2>&1 || run useradd --system --home-dir "$BHOME" --shell /usr/sbin/nologin om-broker
run install -d -o root -g root -m 0755 "$PREFIX" "$SNAP" /etc/openmontage /etc/om-broker
run install -d -o om-broker -g om-broker -m 0700 "$STATE" "$BHOME"
run install -d -o om-broker -g om-broker -m 0755 "$OUTBOX"
if [ "$DRY" = 0 ]; then
  asowner "${GITSAFE[@]}" archive --format=tar "$COMMIT" | tar -x --no-same-owner -C "$SNAP"
  chown -R root:root "$SNAP"; chmod -R go-w,u-w "$SNAP"; chmod u+w "$SNAP"
fi
run python3 -m venv "$PREFIX/venv-$COMMIT"
run "$PREFIX/venv-$COMMIT/bin/pip" install --no-input -r "$SNAP/requirements.txt"
run chown -R root:root "$PREFIX/venv-$COMMIT"
run chmod -R go-w "$PREFIX/venv-$COMMIT"
if command -v npm >/dev/null 2>&1; then
  run npm install -g --prefix "$PREFIX/node" @klingai/cli-global --registry=https://registry.npmjs.org
  run chown -R root:root "$PREFIX/node"
fi
run ln -sfn "$SNAP" "$PREFIX/current"
run ln -sfn "$PREFIX/venv-$COMMIT" "$PREFIX/venv"

if [ -n "$ENV_FROM" ]; then
  run install -o root -g om-broker -m 0640 "$ENV_FROM" "$ENVFILE"
fi
if [ -n "$KLING_FROM" ]; then
  run install -d -o om-broker -g om-broker -m 0700 "$BHOME/.kling"
  run install -o om-broker -g om-broker -m 0600 "$KLING_FROM/.credentials" "$BHOME/.kling/.credentials"
fi

POLICY_JSON=$(cat <<JSON
{"schema": "openmontage.production_control@1", "trust_anchor": "$ANCHOR",
 "broker": {"socket": "$SOCKDIR/broker.sock"}, "installed_commit": "$COMMIT"}
JSON
)
if [ "$DRY" = 1 ]; then echo "+ write $POLICY: $POLICY_JSON"; else
  printf '%s\n' "$POLICY_JSON" > "$POLICY"; chown root:root "$POLICY"; chmod 0644 "$POLICY"; fi

UNIT_TXT=$(cat <<UNITEOF
[Unit]
Description=OpenMontage production-control broker (paid provider calls under owner authority)
After=network-online.target

[Service]
User=om-broker
Group=om-broker
WorkingDirectory=$PREFIX/current
Environment=HOME=$BHOME
Environment=KLING_CLI=$PREFIX/node/bin/kling
EnvironmentFile=-$ENVFILE
ExecStart=$PREFIX/venv/bin/python -I -m lib.production_control serve --socket $SOCKDIR/broker.sock --state $STATE --outbox $OUTBOX --anchor $ANCHOR
RuntimeDirectory=om-broker
RuntimeDirectoryMode=0755
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$STATE $OUTBOX $BHOME
PrivateTmp=yes
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNITEOF
)
if [ "$DRY" = 1 ]; then echo "+ write $UNIT"; else printf '%s\n' "$UNIT_TXT" > "$UNIT"; chmod 0644 "$UNIT"; fi
run systemctl daemon-reload
run systemctl enable --now om-broker.service

cat <<EOF

Broker installed for OpenMontage $COMMIT. Remaining OWNER steps (the broker is only a boundary once they are done):
  1. Remove provider credentials from your own account so agent-run code cannot use them:
       rm ~/.kling/.credentials ; remove the *_API_KEY lines from $OM/.env (they now live in $ENVFILE)
  2. Make sure sudo asks for a password for your user (no NOPASSWD rule, no cached timestamp:
       run 'sudo -k' and keep timestamp_timeout low); otherwise any agent-run code can undo all of this.
  3. If Kling credentials were not copied: sudo -u om-broker -H $PREFIX/node/bin/kling login
  4. Verify: cd $OM && .venv/bin/python -m lib.production_control doctor --project <film project>
EOF

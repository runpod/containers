#!/usr/bin/env bash
# Checks the opt-in sshd of a sandbox image from the host, both ways it can
# boot: without PUBLIC_KEY (every sandbox not created with startSsh) nothing may
# listen on port 22; with it, the image user logs in with that key only.
#
#   check.sh IMAGE USER
#
# Needs docker, ssh, scp and rsync on the host.
set -euo pipefail

IMAGE="$1"
USER_NAME="$2"

say() { printf "  %-14s %s\n" "$1" "$2"; }

WORK="$(mktemp -d)"
CIDS=()
cleanup() {
  for cid in "${CIDS[@]}"; do docker rm -f "$cid" > /dev/null 2>&1 || true; done
  rm -rf "$WORK"
}
trap cleanup EXIT

# Port 22 in LISTEN state, read from /proc so the check needs no ss/netstat.
listening_22() {
  docker exec "$1" sh -c 'cat /proc/net/tcp /proc/net/tcp6 2> /dev/null' |
    awk '$2 ~ /:0016$/ && $4 == "0A" { found = 1 } END { exit !found }'
}

sshd_running() {
  docker exec "$1" sh -c 'grep -qx sshd /proc/[0-9]*/comm 2> /dev/null'
}

# Baked host keys would be shared by every sandbox started from the image.
if docker run --rm --entrypoint sh "$IMAGE" -c 'ls /etc/ssh/ssh_host_* 2> /dev/null | grep .'; then
  echo "::error::host keys baked into $IMAGE"
  exit 1
fi
docker run --rm --entrypoint sh "$IMAGE" -c 'test -x /usr/sbin/sshd && command -v rsync > /dev/null'
say ssh-packages "sshd and rsync installed, no host keys in the image"

# --- Without PUBLIC_KEY: the image must behave as if sshd were not there. ---
CID="$(docker run -d "$IMAGE")"
CIDS+=("$CID")
sleep 5
docker exec "$CID" true
if sshd_running "$CID" || listening_22 "$CID"; then
  echo "::error::sshd runs without PUBLIC_KEY in $IMAGE"
  docker logs "$CID" 2>&1 | tail -20
  exit 1
fi
if docker exec "$CID" sh -c 'ls /etc/ssh/ssh_host_* "$HOME/.ssh/authorized_keys" 2> /dev/null | grep .'; then
  echo "::error::sshd setup ran without PUBLIC_KEY in $IMAGE"
  exit 1
fi
say no-key "no sshd, nothing on :22, no keys written"

# --- With PUBLIC_KEY: key-only login as the image user. ---
ssh-keygen -q -t ed25519 -N '' -C sandbox-check -f "$WORK/id"
CID="$(docker run -d -p 127.0.0.1::22 \
  -e PUBLIC_KEY="$(cat "$WORK/id.pub")" -e SANDBOX_CHECK=from-create "$IMAGE")"
CIDS+=("$CID")
PORT="$(docker port "$CID" 22/tcp | head -1 | sed 's/.*://')"

OPTS=(-i "$WORK/id" -o BatchMode=yes -o IdentitiesOnly=yes
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR
  -o ConnectTimeout=5)
rssh() { ssh "${OPTS[@]}" -p "$PORT" "$USER_NAME@127.0.0.1" "$@"; }

for _ in $(seq 1 30); do
  rssh true 2> /dev/null && break
  sleep 2
done
if ! rssh true; then
  echo "::error::ssh login as $USER_NAME failed"
  docker logs "$CID" 2>&1 | tail -20
  docker exec "$CID" sudo -n cat /var/log/sshd.log 2>&1 | tail -20 || true
  exit 1
fi

# The keepalive is still the container's command: sshd runs beside it, not
# instead of it.
test "$(docker inspect -f '{{.State.Running}}' "$CID")" = true
test "$(rssh id -un)" = "$USER_NAME"
say login "$USER_NAME@127.0.0.1:$PORT with the PUBLIC_KEY key"

# A non-interactive `ssh host cmd` must see the sandbox's environment.
# shellcheck disable=SC2016 # expanded by the remote shell
test "$(rssh 'echo "$SANDBOX_CHECK"')" = from-create
# shellcheck disable=SC2016 # expanded by the remote shell
if rssh 'test -n "${PUBLIC_KEY:-}"'; then
  echo "::error::PUBLIC_KEY leaked into ssh sessions"
  exit 1
fi
# The env is read from PID 1 at login, never saved: values passed at create
# time (API keys) must not end up in a file.
if docker exec "$CID" grep -rqs from-create /home /tmp; then
  echo "::error::the container env was written to disk"
  exit 1
fi
say env "container env reaches ssh sessions, PUBLIC_KEY does not, nothing on disk"

test "$(rssh 'stat -c %a ~/.ssh ~/.ssh/authorized_keys' | tr '\n' ' ')" = "700 600 "
# The 077 umask is only for the key files; the command keeps the default.
CHILD="$(docker exec "$CID" sh -c 'cut -d" " -f1 /proc/1/task/1/children')"
test "$(docker exec "$CID" awk '/^Umask/ {print $2}' "/proc/$CHILD/status")" = 0022
say modes ".ssh 700, authorized_keys 600, command umask 0022"

# What sshd actually enforces, after every Include is resolved.
EFFECTIVE="$(docker exec "$CID" sudo -n /usr/sbin/sshd -T)"
for want in "passwordauthentication no" "kbdinteractiveauthentication no" \
  "permitrootlogin no" "pubkeyauthentication yes"; do
  grep -qx "$want" <<< "$EFFECTIVE" || { echo "::error::sshd -T lacks '$want'"; exit 1; }
done
if ssh "${OPTS[@]}" -p "$PORT" root@127.0.0.1 true 2> /dev/null; then
  echo "::error::root login accepted"
  exit 1
fi
say sshd-config "key-only, no passwords, no root login"

head -c 4194304 /dev/urandom > "$WORK/blob"
scp -q "${OPTS[@]}" -P "$PORT" "$WORK/blob" "$USER_NAME@127.0.0.1:/tmp/blob"
rsync -a -e "ssh ${OPTS[*]} -p $PORT" "$USER_NAME@127.0.0.1:/tmp/blob" "$WORK/blob.back"
cmp "$WORK/blob" "$WORK/blob.back"
say transfer "4 MB scp up and rsync back, identical"

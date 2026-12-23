#!/bin/bash
# Sits between tini and the command in every sandbox image. A sandbox
# replaces CMD with its own keepalive, so this is the only place sshd can be
# started from. The platform sets PUBLIC_KEY only for a sandbox created with
# startSsh: true; without it nothing below runs, and the command starts
# exactly as it would without this script.
set -u

start_sshd() {
    local source_line='[ -r /usr/local/lib/sandbox-ssh-env.sh ] && . /usr/local/lib/sandbox-ssh-env.sh'

    # First line, because the stock ~/.bashrc returns early for the
    # non-interactive shell that `ssh host cmd` runs.
    if ! grep -qxF "$source_line" "$HOME/.bashrc" 2> /dev/null; then
        { printf '%s\n' "$source_line"; cat "$HOME/.bashrc" 2> /dev/null || true; } > "$HOME/.bashrc.new" &&
            mv "$HOME/.bashrc.new" "$HOME/.bashrc" || return
    fi

    # umask in a subshell: the files are never readable by others, not even
    # briefly, and sshd and the command keep the default umask.
    (
        umask 077 &&
            install -d -m 700 "$HOME/.ssh" &&
            printf '%s\n' "$PUBLIC_KEY" > "$HOME/.ssh/authorized_keys"
    ) || return

    # Host keys are made per sandbox and never baked into the image, where
    # every sandbox would share them.
    sudo -n ssh-keygen -A &&
        sudo -n install -d -m 755 /run/sshd &&
        sudo -n /usr/sbin/sshd -E /var/log/sshd.log || return

    echo "sshd: listening on port 22, key-only login as $(id -un)"
}

if [ -n "${PUBLIC_KEY:-}" ]; then
    start_sshd || echo "sshd: not started, see /var/log/sshd.log; the sandbox runs without it" >&2
fi

exec "$@"

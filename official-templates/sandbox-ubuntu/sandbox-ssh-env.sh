# shellcheck shell=bash
# Sourced from ~/.bashrc once sandbox-entrypoint has started sshd. sshd starts
# every session with a clean environment, which would drop the image's ENV
# (PIP_BREAK_SYSTEM_PACKAGES, PLAYWRIGHT_BROWSERS_PATH, ...) and whatever the
# sandbox was created with. They are read from PID 1 at login rather than
# saved to a file, so values passed at create time (API keys) never land on
# disk, and a restarted container never sees a previous boot's values.
if [ -n "${SSH_CONNECTION:-}" ] && [ -z "${SANDBOX_SSH_ENV:-}" ] && [ -r /proc/1/environ ]; then
    while IFS= read -r -d '' _sandbox_kv; do
        case "${_sandbox_kv%%=*}" in
            PUBLIC_KEY | HOME | PWD | OLDPWD | SHLVL | HOSTNAME | TERM | USER | LOGNAME | SHELL) ;;
            '' | [0-9]* | *[!A-Za-z0-9_]*) ;;
            *) export "${_sandbox_kv?}" ;;
        esac
    done < /proc/1/environ
    unset _sandbox_kv
    # Nested shells keep what the login shell set up, including the user's
    # own changes since.
    export SANDBOX_SSH_ENV=1
fi

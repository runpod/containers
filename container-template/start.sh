#!/bin/bash
set -e # Exit the script if any statement returns a non-true return value

# ---------------------------------------------------------------------------- #
#                          Function Definitions                                #
# ---------------------------------------------------------------------------- #

# Start nginx service
start_nginx() {
    echo "Starting Nginx service..."
    service nginx start
}

# Execute script if exists
execute_script() {
    local script_path=$1
    local script_msg=$2
    if [[ -f ${script_path} ]]; then
        echo "${script_msg}"
        bash "${script_path}"
    fi
}

# Setup ssh
setup_ssh() {
    if [[ $PUBLIC_KEY ]]; then
        echo "Setting up SSH..."
        mkdir -p ~/.ssh
        echo "$PUBLIC_KEY" >> ~/.ssh/authorized_keys
        chmod 700 -R ~/.ssh

        if [[ ! -f /etc/ssh/ssh_host_rsa_key ]]; then
            ssh-keygen -t rsa -f /etc/ssh/ssh_host_rsa_key -q -N ''
            echo "RSA key fingerprint:"
            ssh-keygen -lf /etc/ssh/ssh_host_rsa_key.pub
        fi

        if [[ ! -f /etc/ssh/ssh_host_dsa_key ]] && ssh -Q key | grep -qx ssh-dss; then
            ssh-keygen -t dsa -f /etc/ssh/ssh_host_dsa_key -q -N ''
            echo "DSA key fingerprint:"
            ssh-keygen -lf /etc/ssh/ssh_host_dsa_key.pub
        fi

        if [[ ! -f /etc/ssh/ssh_host_ecdsa_key ]]; then
            ssh-keygen -t ecdsa -f /etc/ssh/ssh_host_ecdsa_key -q -N ''
            echo "ECDSA key fingerprint:"
            ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub
        fi

        if [[ ! -f /etc/ssh/ssh_host_ed25519_key ]]; then
            ssh-keygen -t ed25519 -f /etc/ssh/ssh_host_ed25519_key -q -N ''
            echo "ED25519 key fingerprint:"
            ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
        fi

        service ssh start

        echo "SSH host keys:"
        for key in /etc/ssh/*.pub; do
            echo "Key: $key"
            ssh-keygen -lf "$key"
        done
    else
        echo "PUBLIC_KEY is not set; sshd was not started and port 22 stays"
        echo "closed. Connecting through ssh.runpod.io is unaffected. For port"
        echo "22, set PUBLIC_KEY and restart the pod."
    fi
}

# Export env vars
export_env_vars() {
    echo "Exporting environment variables..."
    printenv | grep -E '^[A-Z_][A-Z0-9_]*=' | grep -v '^PUBLIC_KEY' | awk -F = '{ val = $0; sub(/^[^=]*=/, "", val); print "export " $1 "=\"" val "\"" }' > /etc/rp_environment
    if ! grep -q 'source /etc/rp_environment' ~/.bashrc; then
        echo 'source /etc/rp_environment' >> ~/.bashrc
    fi
}

# Sets origin_args to the Origin Jupyter on port $1 accepts besides its own
# Host.
#
# Jupyter refuses a cross-origin request or websocket unless Origin matches
# Host or the allow list. Behind Runpod's proxy, Host is the node's internal
# address, so the pod's public proxy URL has to be allowed by name. Nothing
# broader by default: other proxy origins must not reach this Jupyter
# (STO-1385). Without a pod ID (plain docker run) only the same-origin check
# applies.
#
# JUPYTER_ALLOW_ORIGIN_PAT is a regex of further origins to accept (Colab's
# local runtime, a dashboard on another port). It is added to the pod's own
# origin, never replaces it, so setting it cannot lock out the console. It
# is anchored at the end: older jupyter_server matches only a prefix, so
# colab\.research\.google\.com would also admit ….google.com.evil.com.
# A pattern Python can't compile is ignored with a warning: Jupyter would
# otherwise die on it at startup. It must compile alone, so unbalanced
# parens can't escape the anchoring group, and joined to the pod's own,
# because a global flag like (?i) is only valid at the very start.
jupyter_origin_args() {
    origin_args=()
    local pod_id=${RUNPOD_POD_ID,,} pats=()
    [[ $pod_id =~ ^[a-z0-9]+$ ]] && pats+=("https://${pod_id}-${1}\.(dev-)?proxy\.runpod\.net$")
    local IFS='|'
    if [[ ${JUPYTER_ALLOW_ORIGIN_PAT:-} ]]; then
        local cand=("${pats[@]}" "(?:${JUPYTER_ALLOW_ORIGIN_PAT})$")
        if python3 -c 'import re, sys; [re.compile(p) for p in sys.argv[1:]]' "$JUPYTER_ALLOW_ORIGIN_PAT" "${cand[*]}" 2>/dev/null; then
            pats=("${cand[@]}")
        else
            echo "WARNING: JUPYTER_ALLOW_ORIGIN_PAT is not a valid regex; ignoring it (use .* to allow any origin)." >&2
        fi
    fi
    (( ${#pats[@]} )) || return 0
    origin_args=("--ServerApp.allow_origin_pat=${pats[*]}")
}

# Start jupyter lab
#
# JUPYTER_DISABLE_AUTH=true runs with no token, a set JUPYTER_PASSWORD becomes
# the token, and anything else leaves Jupyter off. No token is generated here
# because the console never sees one minted in the container.
start_jupyter() {
    local JUPYTER_TOKEN
    if [[ ${JUPYTER_DISABLE_AUTH:-} == "true" ]]; then
        echo "WARNING: JUPYTER_DISABLE_AUTH=true -- starting JupyterLab with NO authentication."
        echo "WARNING: anyone with this pod's :8888 proxy URL gets a root shell and full access to /workspace."
        JUPYTER_TOKEN=""
    elif [[ $JUPYTER_PASSWORD ]]; then
        JUPYTER_TOKEN="$JUPYTER_PASSWORD"
    else
        echo "JUPYTER_PASSWORD is not set; skipping JupyterLab. Redeploy with"
        echo "\"Start Jupyter notebook\" enabled, set JUPYTER_PASSWORD yourself, or set"
        echo "JUPYTER_DISABLE_AUTH=true to run it with no password (understand the risk)."
        return 0
    fi

    echo "Starting Jupyter Lab..."
    # root_dir defaults to the process's cwd and preferred_dir has to sit
    # under it, so both are stated explicitly rather than left to wherever
    # start.sh was invoked from.
    mkdir -p /workspace || echo "could not create /workspace; JupyterLab will open at /" >&2
    # The proxy only reaches the port the template exposes, so Jupyter must not
    # drift to another one when it is taken: port_retries=0 makes it exit.
    # That is deliberate, and like any startup failure caught below it can
    # stop the boot: a /pre_start.sh must leave 8888 free.
    local port=8888 origin_args=()
    jupyter_origin_args "$port"
    nohup python -m jupyter lab --allow-root --no-browser --port="$port" --ServerApp.port_retries=0 --ip=* --FileContentsManager.delete_to_trash=False --ServerApp.terminado_settings='{"shell_command":["/bin/bash"]}' --IdentityProvider.token="$JUPYTER_TOKEN" "${origin_args[@]}" --ServerApp.root_dir=/ --ServerApp.preferred_dir=/workspace &> /jupyter.log &
    JUPYTER_PID=$!
    sleep 2
    if kill -0 "$JUPYTER_PID" 2>/dev/null; then
        echo "Jupyter Lab started (pid=$JUPYTER_PID)"
    else
        echo "Jupyter Lab FAILED to start. /jupyter.log:" >&2
        cat /jupyter.log >&2
        return 1
    fi
}

# ---------------------------------------------------------------------------- #
#                               Main Program                                   #
# ---------------------------------------------------------------------------- #

start_nginx

execute_script "/pre_start.sh" "Running pre-start script..."

echo "Pod Started"

setup_ssh
start_jupyter
export_env_vars

echo "Start script(s) finished, Pod is ready to use."

execute_script "/post_start.sh" "Running post-start script..."

sleep infinity

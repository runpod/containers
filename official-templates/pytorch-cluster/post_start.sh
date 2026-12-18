#!/bin/bash
# ---------------------------------------------------------------------------- #
# pytorch-cluster post-start hook
#
# Invoked by the shared /start.sh (`execute_script "/post_start.sh"`). Its only
# jobs are (1) render the Prometheus scrape config on the head node and (2) hand
# every long-running daemon to supervisord, which owns process lifecycle
# (autorestart, logging). This script must never hard-fail the pod, so it runs
# without `set -e` and always exits 0.
# ---------------------------------------------------------------------------- #
set +e

log() { echo "[cluster] $*"; }

PROM_CONFIG=/etc/prometheus/prometheus.yml
SUPERVISOR_CONF=/etc/supervisor/supervisord.conf

# Supervisor expands this variable while reading the whole config, including on
# worker nodes. Fall back when it is unset or empty so a missing Console value
# cannot stop supervisord and the node exporters from starting.
export PROMETHEUS_STORAGE_PATH="${PROMETHEUS_STORAGE_PATH:-/var/lib/prometheus}"

# The control plane gives rank 0 the head role, so the rank decides it (not the
# node-0 hostname), the rule ray-cluster's Ray entrypoint shares. A pod with no
# NODE_RANK (not a cluster pod) is not a head.
is_head_node() { [[ "${NODE_RANK:-}" == "0" ]]; }

# True when the container was handed a MIG slice rather than a whole GPU.
# `nvidia-smi -L` lists MIG devices as "  MIG 1g.24gb Device 0: (UUID: MIG-...)".
# Keep in sync with the smoke test (tests/runpod_smoke/checks.py).
is_mig_gpu() {
    [[ "${NVIDIA_VISIBLE_DEVICES:-}" == *MIG-* ]] && return 0
    nvidia-smi -L 2>/dev/null | grep -q 'MIG'
}

# Build /etc/prometheus/prometheus.yml with one node_exporter (:9100) and one
# dcgm-exporter (:9400) target per peer. Peers are every hostname in /etc/hosts
# that starts with "node-"; falls back to localhost when none are present.
render_prometheus_config() {
    local nodes
    nodes=$(awk '{for (i = 2; i <= NF; i++) if ($i ~ /^node-/) print $i}' /etc/hosts | sort -u)
    if [[ -z "$nodes" ]]; then
        log "no node-* entries in /etc/hosts; scraping localhost only"
        nodes=$(hostname -s)
    fi
    log "prometheus scrape targets: $(echo "$nodes" | tr '\n' ' ')"

    {
        echo "global:"
        echo "  scrape_interval: 15s"
        echo "  evaluation_interval: 15s"
        echo ""
        echo "scrape_configs:"
        echo "  - job_name: node"
        echo "    static_configs:"
        echo "      - targets:"
        for n in $nodes; do echo "          - '${n}:9100'"; done
        echo "  - job_name: dcgm"
        echo "    static_configs:"
        echo "      - targets:"
        for n in $nodes; do echo "          - '${n}:9400'"; done
    } > "$PROM_CONFIG"
}

# Render the scrape config before supervisord starts so Prometheus has it ready.
if is_head_node; then
    log "NODE_RANK=0 (head node): rendering Prometheus config"
    render_prometheus_config

    # Behind the Runpod proxy the browser origin is
    # <pod-id>-8889.proxy.runpod.net, which Grafana's CSRF check must trust or
    # datasource queries fail with "origin not allowed". Derive it from the pod
    # id and export before supervisord starts so Grafana inherits it.
    # Proxy base domain — override with RUNPOD_PROXY_BASE for dev pods
    # (dev-proxy.runpod.net). Defaults to the production proxy. A template's
    # env can set both, and this origin is one Grafana's CSRF check trusts, so
    # only a Runpod proxy and a plain pod id are taken.
    if [[ -n "${RUNPOD_POD_ID:-}" ]]; then
        proxy_base="${RUNPOD_PROXY_BASE:-proxy.runpod.net}"
        if [[ "$proxy_base" =~ ^(dev-)?proxy\.runpod\.net$ && "$RUNPOD_POD_ID" =~ ^[a-z0-9]+$ ]]; then
            grafana_host="${RUNPOD_POD_ID}-8889.${proxy_base}"
            export GF_SERVER_ROOT_URL="https://${grafana_host}/"
            export GF_SECURITY_CSRF_TRUSTED_ORIGINS="${grafana_host}"
            log "grafana root_url = https://${grafana_host}/"
        else
            log "warn: RUNPOD_POD_ID '${RUNPOD_POD_ID}' / RUNPOD_PROXY_BASE '${proxy_base}' is not a Runpod proxy host; leaving Grafana's root_url unset"
        fi
    fi

    # No admin/admin: give the built-in admin account a random password so it
    # can't be used. Combined with disable_login_form + disabled basic auth
    # (grafana.ini), the ONLY way in is the auth proxy.
    GF_SECURITY_ADMIN_PASSWORD="$(openssl rand -base64 24 2>/dev/null || head -c 18 /dev/urandom | base64)"
    export GF_SECURITY_ADMIN_PASSWORD
    
    # Auto-login is handled by the grafana-proxy: it checks ?token= against the
    # shared secret JUPYTER_PASSWORD (reused from Jupyter) and injects the
    # auth.proxy identity header. Nothing to set up here.
fi

# Start supervisord (daemonizes, then returns). Brings up the autostart=true
# exporters on every node.
if supervisorctl status >/dev/null 2>&1; then
    log "supervisord already running"
else
    log "starting supervisord"
    supervisord -c "$SUPERVISOR_CONF"
    # Wait for the control socket to come up before issuing commands.
    for _ in {1..10}; do
        supervisorctl status >/dev/null 2>&1 && break
        sleep 1
    done
fi

# dcgm-exporter runs embedded DCGM, which can't initialise inside a MIG slice
# without CAP_SYS_ADMIN — it would only crash-loop. Skip it there.
if is_mig_gpu; then
    log "GPU is a MIG slice; dcgm-exporter not started (embedded DCGM unsupported on MIG)"
else
    log "starting dcgm-exporter"
    supervisorctl start dcgm-exporter
fi

# Head-node only: start the (autostart=false) Prometheus + Grafana programs.
if is_head_node; then
    log "starting Prometheus + Grafana + grafana-proxy"
    supervisorctl start prometheus grafana grafana-proxy
else
    log "not the head node; Prometheus/Grafana stay stopped"
fi

log "post-start complete"
exit 0

#!/usr/bin/env bash
# Cluster test for the ray-cluster image. CPU-only, no Runpod credentials:
# runs the built image under plain Docker with fixture topology env and checks
# what Runpod depends on.
#
#   1. the com.runpod.ray-cluster.contract label and ENTRYPOINT are present,
#      and the image's ENV sets RAY_DASHBOARD_PORT and RAY_METRICS_PORT,
#      which Runpod reads;
#   2. an empty or invalid port, or a dashboard or metrics port set through
#      RAY_START_EXTRA_ARGS, fails the boot with an error naming the variable;
#   3. a pod with no NODE_RANK boots its CMD without Ray; on the inference
#      variant, a head whose LITELLM_MASTER_KEY is unset or is the Ray token
#      or JUPYTER_PASSWORD serves nothing (STO-1388);
#   4. a 2-node cluster forms from only the topology the image depends on
#      (NODE_RANK, NUM_NODES and the node-N entries in /etc/hosts; none of the
#      passed-through PRIMARY_ADDR/NODE_ADDR/NODE_ROLE). The worker starts
#      first, while node-0 is missing from its /etc/hosts (head not running),
#      must run its CMD meanwhile, and must join once node-0 is added. Then:
#      the head dashboard's /api/gcs_healthz reports success and its State
#      API node list ($NODES_PATH) has both nodes ALIVE at their addresses,
#      and both serve Ray metrics. The cluster runs on non-default dashboard
#      and metrics ports, so every check below also proves an override is
#      honoured. The dashboard and metrics checks run from the worker.
#   5. Ray token auth: the dashboard reports token mode; its API answers 401
#      with no token and 403 with a wrong one (the head's JUPYTER_PASSWORD,
#      which RAY_DASHBOARD_PASSWORD outranks), and 200 with the bearer token;
#      the dashboard agent (52365) refuses a job submission with no token;
#      /api/authenticate sets the session cookie the UI rides, and so does
#      nginx's front door on 8266 for a ?token= link, still checked by Ray. On
#      Runpod (RUNPOD_POD_ID), a login at / bounces through Grafana's
#      /runpod-login while a deep link keeps its path, but only when
#      X-Forwarded-Host names this pod's own proxy host. The front door
#      stays closed (403) on a worker. The worker
#      takes its token from JUPYTER_PASSWORD, so its join (step 4) proves both
#      fallbacks resolve to one cluster token. A boot with no secret, or with
#      RAY_AUTH_MODE=disabled, is refused (step 2): there is no opt-out.
#   6. a restarted head is a new GCS: the worker, left running, must notice its
#      raylet exited and rejoin the new head by itself.
#
# Usage: cluster.sh <image-ref> [<image-ref>...]
set -euo pipefail

# The com.runpod.ray-cluster.contract value Runpod requires.
readonly LABEL_VERSION=v1
# The formation's dashboard and metrics ports, set through RAY_DASHBOARD_PORT
# and RAY_METRICS_PORT to values other than the image's defaults. The metrics
# port stays below the ephemeral range and outside Ray's worker ports.
readonly DASHBOARD_PORT=8275
readonly METRICS_PORT=20227
# nginx's browser front door to the dashboard (config/nginx/ray-dashboard.conf).
readonly FRONT_PORT=8266
readonly AGENT_PORT=52365
# The cluster token: the head gets it as RAY_DASHBOARD_PASSWORD, the worker as
# JUPYTER_PASSWORD. The head's own JUPYTER_PASSWORD is the wrong token.
readonly TOKEN=cluster-test-token
readonly HEAD_JUPYTER_PASSWORD=cluster-test-jupyter
readonly SUBNET=172.31.250.0/24
readonly HEAD_IP=172.31.250.10
readonly WORKER_IP=172.31.250.11
# The State API's ALIVE nodes, read from the
# GCS. Not /nodes?view=summary, whose cache can trail the GCS.
readonly NODES_PATH='/api/v0/nodes?filter_keys=state&filter_predicates=%3D&filter_values=ALIVE&limit=10000'

fail() {
    echo "FAIL: $*" >&2
    exit 1
}
pass() { echo "ok: $*"; }

[[ $# -gt 0 ]] || fail "usage: $0 <image-ref> [<image-ref>...]"

run_id="raycluster-$$"
cleanup() {
    docker rm -f "$run_id-head" "$run_id-worker" > /dev/null 2>&1 || true
    docker network rm "$run_id" > /dev/null 2>&1 || true
}
trap cleanup EXIT

# expect_boot_error <image> <description> <message> <docker run args...>: the
# boot is refused, reporting <message>.
expect_boot_error() {
    local image=$1 what=$2 want=$3 out
    shift 3
    if out=$(docker run --rm -e NODE_RANK=0 --add-host node-0:127.0.0.1 "$@" "$image" true 2>&1); then
        fail "$what: boot with [$*] succeeded; want it refused"
    fi
    grep -qF "$want" <<< "$out" || fail "$what: boot with [$*] did not report '$want'; got: $out"
    pass "refused: $what"
}

# expect_boot_log <image> <description> <log line> <docker run args...>: the
# boot is accepted and logs <log line>. It runs as rank 1 with no node-0 in
# /etc/hosts, so its background join stops at the head wait with its input
# parsed and no Ray started; the CMD sleeps long enough for that wait to log,
# and the timeout ends it.
expect_boot_log() {
    local image=$1 what=$2 want=$3 out
    shift 3
    out=$(docker run --rm -e NODE_RANK=1 --add-host node-1:127.0.0.1 "$@" \
        --entrypoint timeout "$image" 10 /opt/runpod/ray/entrypoint sleep 5 2>&1) || true
    grep -qF "$want" <<< "$out" || fail "$what: boot with [$*] did not log '$want'; got: $out"
    pass "accepted: $what"
}

# expect_inference_refusal <image> <description> <message> <docker run args...>:
# an inference head with a model set boots Ray and its CMD, which reports
# <message> and starts none of the download, vLLM or LiteLLM, leaves no master
# key for Prometheus, and never logs the key.
expect_inference_refusal() {
    local image=$1 what=$2 want=$3 name=$run_id-head arg key='' procs
    shift 3
    for arg in "$@"; do
        [[ "$arg" == LITELLM_MASTER_KEY=* ]] && key=${arg#*=}
    done
    docker run -d --name "$name" -e NODE_RANK=0 --add-host node-0:127.0.0.1 --shm-size=1g \
        -e MODEL_REPO=Qwen/Qwen3-0.6B "$@" "$image" > /dev/null
    wait_for "$what: '$want' in the head log" 180 head_logged "$want"
    # The bracket keeps this command's own cmdline from matching.
    procs=$(docker exec "$name" bash -c \
        'for f in /proc/[0-9]*/cmdline; do tr "\0" " " < "$f" 2> /dev/null; echo; done | grep -E "[v]llm|[l]itellm|[d]ownload_model"') &&
        fail "$what: started anyway: $procs"
    ! docker exec "$name" test -e /etc/litellm/master_key || fail "$what: left /etc/litellm/master_key"
    if [[ -n "$key" ]] && docker logs "$name" 2>&1 | grep -qF -- "$key"; then
        fail "$what: the key reached the log"
    fi
    docker rm -f "$name" > /dev/null
    pass "inference refused: $what"
}

head_logged() { # <text>
    docker logs "$run_id-head" 2>&1 | grep -qF -- "$1"
}

# expect_front_door <image> <env>... < rows: boots a head with the env and
# opens the front door's ?token= link once per row. Each row is
# <description>|<X-Forwarded-Host>|<path>|<want>, where <want> is the whole
# redirect, or a path on the front door itself. Only nginx answers, so the
# head needs no Grafana.
expect_front_door() {
    local image=$1 env args=() rows got redirects=() redirect description forwarded path want i=0
    shift
    for env in "$@"; do args+=(-e "$env"); done
    rows=$(cat)
    # The head's own logs come first; the redirects are the lines marked here.
    got=$(docker run --rm -e NODE_RANK=0 --add-host node-0:127.0.0.1 --shm-size=1g "${args[@]}" \
        -e RAY_DASHBOARD_PASSWORD="$TOKEN" -e ROWS="$rows" "$image" bash -c "nginx &&
            while IFS='|' read -r _ forwarded path _; do
                curl -sS -o /dev/null -w 'redirect=%{redirect_url}\n' -H \"X-Forwarded-Host: \$forwarded\" \
                    \"http://127.0.0.1:$FRONT_PORT\$path?token=$TOKEN\"
            done <<< \"\$ROWS\"") || fail "a head with [$*] did not boot"
    while read -r redirect; do redirects+=("$redirect"); done < <(sed -n 's/^redirect=//p' <<< "$got")
    while IFS='|' read -r description forwarded path want; do
        [[ "$want" == /* ]] && want=http://127.0.0.1:$FRONT_PORT$want
        [[ "${redirects[i]:-}" == "$want" ]] ||
            fail "front door, $description ([$*], X-Forwarded-Host '$forwarded', $path): want $want, got ${redirects[i]:-nothing}"
        pass "front door: $description"
        i=$((i + 1))
    done <<< "$rows"
}

# run_rows <check> <image> <row>...: each row is <description>|<want>|<env>...,
# run as <check> <image> <description> <want> -e <env>...
run_rows() {
    local check=$1 image=$2 row env fields args
    shift 2
    for row in "$@"; do
        IFS='|' read -ra fields <<< "$row"
        args=()
        for env in "${fields[@]:2}"; do args+=(-e "$env"); done
        "$check" "$image" "${fields[0]}" "${fields[1]}" "${args[@]}"
    done
}

# Runs a command in the worker container (reaches the head over the bridge).
in_worker=(docker exec "$run_id-worker")
# The worker's CMD is `sleep infinity`. The entrypoint execs into tini, so tini
# is PID 1 and the CMD is its child. The entrypoint's own sleeps run inside the
# backgrounded rejoin loop, a grandchild, so matching on ppid 1 cannot hit them.
worker_cmd_runs_under_tini() {
    # shellcheck disable=SC2016  # runs in the container, not here
    "${in_worker[@]}" sh -c '
        [ "$(cat /proc/1/comm)" = tini ] || exit 1
        for stat in /proc/[0-9]*/stat; do
            read -r _pid comm _state ppid _rest < "$stat" 2>/dev/null || continue
            [ "$comm" = "(sleep)" ] && [ "$ppid" = 1 ] && exit 0
        done
        exit 1
    '
}

wait_for() { # <description> <timeout_s> <cmd...>
    local what=$1 timeout=$2
    shift 2
    for _ in $(seq 1 "$timeout"); do
        "$@" > /dev/null 2>&1 && return 0
        sleep 1
    done
    docker logs "$run_id-head" 2>&1 | tail -n 30 >&2 || true
    docker logs "$run_id-worker" 2>&1 | tail -n 30 >&2 || true
    fail "$what not reached within ${timeout}s"
}

# dash_code <path> [<curl args>...]: the HTTP status of a dashboard request,
# from the worker over the bridge.
dash_code() {
    local path=$1
    shift
    "${in_worker[@]}" curl -s -o /dev/null -w '%{http_code}' "$@" "http://$HEAD_IP:$DASHBOARD_PORT$path"
}

# The head dashboard's health endpoint. Public under
# token auth, like Ray's other health checks.
head_healthy() {
    "${in_worker[@]}" curl -fsS "http://$HEAD_IP:$DASHBOARD_PORT/api/gcs_healthz" | grep -q success
}

worker_waiting_for_head() {
    docker logs "$run_id-worker" 2>&1 | grep -qF "waiting for the Ray head GCS at node-0"
}

worker_rejoining() {
    docker logs "$run_id-worker" 2>&1 | grep -qF "raylet exited; rejoining"
}

# Body captured first: grep -q exiting early would SIGPIPE curl under pipefail.
serves_ray_metrics() { # <ip>
    local body
    body=$("${in_worker[@]}" curl -fsS "http://$1:$METRICS_PORT/metrics") && grep -q '^ray_' <<< "$body"
}

# Both nodes ALIVE at the addresses they were started with.
both_alive() {
    local alive
    alive=$("${in_worker[@]}" curl -fsS -H "Authorization: Bearer $TOKEN" "http://$HEAD_IP:$DASHBOARD_PORT$NODES_PATH" |
        python3 -c 'import json,sys; print(" ".join(sorted(n["node_ip"] for n in json.load(sys.stdin)["data"]["result"]["result"] if n["state"] == "ALIVE")))') &&
        [[ "$alive" == "$HEAD_IP $WORKER_IP" ]]
}

check_image() {
    local image=$1
    echo "=== $image"

    # 1. Label and entrypoint.
    local label entrypoint
    label=$(docker image inspect -f '{{index .Config.Labels "com.runpod.ray-cluster.contract"}}' "$image")
    [[ "$label" == "$LABEL_VERSION" ]] || fail "label com.runpod.ray-cluster.contract != $LABEL_VERSION"
    entrypoint=$(docker image inspect -f '{{json .Config.Entrypoint}}' "$image")
    [[ "$entrypoint" == '["/opt/runpod/ray/entrypoint"]' ]] || fail "ENTRYPOINT is not /opt/runpod/ray/entrypoint"
    pass "label com.runpod.ray-cluster.contract=$LABEL_VERSION and ENTRYPOINT"

    # Runpod reads the dashboard and metrics ports from the container env,
    # so the image must set both.
    local env default_dashboard_port
    env=$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$image")
    grep -qE '^RAY_METRICS_PORT=[0-9]+$' <<< "$env" || fail "the image ENV does not set RAY_METRICS_PORT"
    default_dashboard_port=$(sed -n 's/^RAY_DASHBOARD_PORT=\([0-9][0-9]*\)$/\1/p' <<< "$env")
    [[ -n "$default_dashboard_port" ]] || fail "the image ENV does not set RAY_DASHBOARD_PORT"
    pass "image ENV sets RAY_DASHBOARD_PORT and RAY_METRICS_PORT"

    # The inherited monitoring bringup (pytorch-cluster after 1.4.1) picks the
    # head by NODE_RANK, like the entrypoint, not by hostname: each hostname
    # here contradicts its rank. The entrypoint is bypassed so no Ray starts.
    local head_check="source <(grep '^is_head_node()' /post_start.cluster.sh) && is_head_node"
    docker run --rm --entrypoint bash --hostname node-1 -e NODE_RANK=0 "$image" -c "$head_check" ||
        fail "inherited post-start: NODE_RANK=0 on hostname node-1 is not the head"
    ! docker run --rm --entrypoint bash --hostname node-0 -e NODE_RANK=1 "$image" -c "$head_check" ||
        fail "inherited post-start: hostname node-0 with NODE_RANK=1 is treated as the head"
    pass "inherited post-start picks the head by NODE_RANK, not hostname"

    # 2. Boot input. Refusals, one row each: <description>|<error the boot
    # must report>|<env>... All are refused before Ray starts.
    local refusals=(
        "metrics port empty|RAY_METRICS_PORT '' is not a TCP port|RAY_METRICS_PORT="
        "dashboard port empty|RAY_DASHBOARD_PORT '' is not a TCP port|RAY_DASHBOARD_PORT="
        "metrics port command injection|RAY_METRICS_PORT '20217; id' is not a TCP port|RAY_METRICS_PORT=20217; id"
        "dashboard port nginx directive injection|RAY_DASHBOARD_PORT '8265; include /etc/passwd' is not a TCP port|RAY_DASHBOARD_PORT=8265; include /etc/passwd"
        "metrics port in extra args|must not set --metrics-export-port|RAY_START_EXTRA_ARGS=--num-cpus=1 --metrics-export-port=9999"
        "dashboard port in extra args, split form|must not set --dashboard-port|RAY_START_EXTRA_ARGS=--dashboard-port 9000"
        "dashboard port on the front door|RAY_DASHBOARD_PORT 8266 is already used by the dashboard front door|RAY_DASHBOARD_PORT=8266"
        "dashboard port on vLLM|RAY_DASHBOARD_PORT 8000 is already used by vLLM|RAY_DASHBOARD_PORT=8000"
        "metrics port on the inference API|RAY_METRICS_PORT 4000 is already used by the inference API (LiteLLM)|RAY_METRICS_PORT=4000"
        "dashboard port on the base nginx|RAY_DASHBOARD_PORT 8081 is already used by nginx|RAY_DASHBOARD_PORT=8081"
        "metrics port on the base nginx|RAY_METRICS_PORT 9091 is already used by nginx|RAY_METRICS_PORT=9091"
        "metrics port on Ray's dashboard metrics|RAY_METRICS_PORT 44227 is already used by Ray's dashboard metrics|RAY_METRICS_PORT=44227"
        "metrics port in Ray's worker port range|RAY_METRICS_PORT 15000 is in Ray's worker port range (10002-19999)|RAY_METRICS_PORT=15000"
        "dashboard port in a custom worker port range|RAY_DASHBOARD_PORT 21000 is in Ray's worker port range (20500-21500)|RAY_DASHBOARD_PORT=21000|RAY_START_EXTRA_ARGS=--min-worker-port 20500 --max-worker-port 21500"
        "worker port maximum 0 means 65535|RAY_METRICS_PORT 25000 is in Ray's worker port range (10002-65535)|RAY_METRICS_PORT=25000|RAY_START_EXTRA_ARGS=--max-worker-port=0"
        "dashboard port in the ephemeral range|RAY_DASHBOARD_PORT 40000 is in the ephemeral port range|RAY_DASHBOARD_PORT=40000"
        "metrics port on Prometheus|RAY_METRICS_PORT 9090 is already used by Prometheus|RAY_METRICS_PORT=9090"
        "metrics port on the dashboard port|RAY_METRICS_PORT $default_dashboard_port is already used by RAY_DASHBOARD_PORT|RAY_METRICS_PORT=$default_dashboard_port"
        "dashboard port on the GCS port|RAY_DASHBOARD_PORT 6379 is already used by RAY_GCS_PORT|RAY_DASHBOARD_PORT=6379"
        "GCS port 0, below range|is not a TCP port|RAY_GCS_PORT=0"
        "GCS port 65536, above range|is not a TCP port|RAY_GCS_PORT=65536"
        "GCS port overflow|is not a TCP port|RAY_GCS_PORT=99999999999999999999"
        "GCS port not a number|is not a TCP port|RAY_GCS_PORT=abc"
        "GCS port command injection|is not a TCP port|RAY_GCS_PORT=6379; touch /tmp/pwned"
        "rank not a number|is not a node rank|NODE_RANK=abc"
        "negative rank|is not a node rank|NODE_RANK=-1"
        "rank overflow|is not a node rank|NODE_RANK=99999999999999999999"
        "rank command injection|is not a node rank|NODE_RANK=0; id"
        "no shared secret (fail closed)|Ray token authentication needs a shared secret"
        "auth off is not supported, in any case|RAY_AUTH_MODE=disabled is not supported|RAY_AUTH_MODE=Disabled|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "auth mode Ray might read as off|is not 'token'|RAY_AUTH_MODE=off|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "missing token file|is not a non-empty file|RAY_AUTH_TOKEN_PATH=/nonexistent"
        "empty token file|is not a non-empty file|RAY_AUTH_TOKEN_PATH=/dev/null"
    )
    run_rows expect_boot_error "$image" "${refusals[@]}"

    # Acceptances, one row each: <description>|<line the boot must log>|<env>...
    local accepts=(
        "GCS port 1, lower bound|GCS at node-0:1|RAY_GCS_PORT=1|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "GCS port 65535, upper bound|GCS at node-0:65535|RAY_GCS_PORT=65535|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "GCS port leading zeros dropped|GCS at node-0:80|RAY_GCS_PORT=00080|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "metrics port in a worker range moved away from it|metrics_port=15000|RAY_METRICS_PORT=15000|RAY_START_EXTRA_ARGS=--min-worker-port=20000 --max-worker-port=29999|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "worker port minimum 0 is no pool, default ports stay|GCS at node-0:6379|RAY_START_EXTRA_ARGS=--min-worker-port=0|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "a worker port list replaces the range|metrics_port=15000|RAY_METRICS_PORT=15000|RAY_START_EXTRA_ARGS=--worker-port-list=20000,20001|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "default metrics port in a widened worker range only warns|warn: RAY_METRICS_PORT 20217 is in Ray's worker port range (10002-65535)|RAY_START_EXTRA_ARGS=--max-worker-port=0|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "metrics port leading zeros dropped|metrics_port=9000|RAY_METRICS_PORT=09000|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "rank leading zeros dropped|role=worker node=node-1 |NODE_RANK=01|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "auth mode is case-insensitive|token authentication on (token from RAY_DASHBOARD_PASSWORD)|RAY_AUTH_MODE=TOKEN|RAY_DASHBOARD_PASSWORD=$TOKEN"
        "RAY_AUTH_TOKEN outranks the passwords|(token from RAY_AUTH_TOKEN)|RAY_AUTH_TOKEN=$TOKEN|RAY_DASHBOARD_PASSWORD=b|JUPYTER_PASSWORD=c"
        "RAY_DASHBOARD_PASSWORD outranks JUPYTER_PASSWORD|(token from RAY_DASHBOARD_PASSWORD)|RAY_DASHBOARD_PASSWORD=$TOKEN|JUPYTER_PASSWORD=c"
        "JUPYTER_PASSWORD is the last fallback|(token from JUPYTER_PASSWORD)|JUPYTER_PASSWORD=$TOKEN"
        "token file|(token from RAY_AUTH_TOKEN_PATH)|RAY_AUTH_TOKEN_PATH=/etc/hostname"
    )
    run_rows expect_boot_log "$image" "${accepts[@]}"

    # 3. Not a cluster pod: CMD runs, Ray does not.
    local plain
    plain=$(docker run --rm "$image" bash -c '[[ -e /tmp/ray ]] && echo ray || echo plain' | tail -n 1) ||
        fail "a pod without NODE_RANK did not boot"
    [[ "$plain" == plain ]] || fail "a pod without NODE_RANK started Ray"
    pass "no NODE_RANK boots CMD without Ray"
    # The image ships the front door closed; only a head's entrypoint opens it.
    plain=$(docker run --rm "$image" bash -c \
        "nginx && curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:$FRONT_PORT/" | tail -n 1)
    [[ "$plain" == 403 ]] || fail "plain pod front door: want 403, got $plain"
    pass "dashboard front door stays closed on a plain pod"

    # 3b. Inference variant only: the API key must not be a secret that opens
    # the rest of the pod (STO-1388). Booted through the real entrypoint, so the
    # Ray token it exports and the JUPYTER_PASSWORD it keeps on the head reach
    # the CMD; the unit tests stub that handoff.
    local variant
    variant=$(docker image inspect -f '{{index .Config.Labels "com.runpod.template.variant"}}' "$image")
    if [[ "$variant" == ray-cluster-inference ]]; then
        local inference_refusals=(
            "API key is the Ray token, from JUPYTER_PASSWORD|LITELLM_MASTER_KEY is the same as the Ray token|JUPYTER_PASSWORD=$TOKEN|LITELLM_MASTER_KEY=$TOKEN"
            "API key is the Ray token, from RAY_DASHBOARD_PASSWORD|LITELLM_MASTER_KEY is the same as the Ray token|RAY_DASHBOARD_PASSWORD=$TOKEN|JUPYTER_PASSWORD=$HEAD_JUPYTER_PASSWORD|LITELLM_MASTER_KEY=$TOKEN"
            "API key is the head's JUPYTER_PASSWORD|LITELLM_MASTER_KEY is the same as JUPYTER_PASSWORD|RAY_DASHBOARD_PASSWORD=$TOKEN|JUPYTER_PASSWORD=$HEAD_JUPYTER_PASSWORD|LITELLM_MASTER_KEY=$HEAD_JUPYTER_PASSWORD"
            "no API key, JUPYTER_PASSWORD is no fallback|LITELLM_MASTER_KEY is not set|JUPYTER_PASSWORD=$TOKEN"
        )
        run_rows expect_inference_refusal "$image" "${inference_refusals[@]}"
    fi

    # 4. Two-node formation. CMD is overridden so only Ray runs. Each pod gets
    # its node-<rank> hostname, as on Runpod (the inherited monitoring stack
    # keys the head off it).
    docker network create --subnet "$SUBNET" "$run_id" > /dev/null
    local topo=(-e NUM_NODES=2 -e RAY_DASHBOARD_PORT="$DASHBOARD_PORT" -e RAY_METRICS_PORT="$METRICS_PORT"
        --shm-size=1g --network "$run_id")

    # The worker starts while the head isn't running: node-0 is not in its
    # /etc/hosts yet. It must wait, not exit or start Ray, and run its CMD
    # meanwhile (on Runpod that is /start.sh, which brings up sshd).
    docker run -d --name "$run_id-worker" --hostname node-1 --ip "$WORKER_IP" "${topo[@]}" \
        --add-host "node-1:$WORKER_IP" -e NODE_RANK=1 -e JUPYTER_PASSWORD="$TOKEN" \
        -e JUPYTER_DISABLE_AUTH=true "$image" sleep infinity > /dev/null
    wait_for "worker waiting for node-0" 120 worker_waiting_for_head
    sleep 10
    local running
    running=$(docker inspect -f '{{.State.Running}}' "$run_id-worker")
    [[ "$running" == true ]] || fail "the worker exited while node-0 was missing"
    ! "${in_worker[@]}" test -e /tmp/ray/session_latest || fail "the worker started Ray with no head to join"
    worker_cmd_runs_under_tini || fail "the worker's CMD is not running while it waits for the head"
    pass "worker waits while node-0 is missing from /etc/hosts, with its CMD running"

    # Jupyter is head-only: the worker must not inherit the Jupyter env, or
    # /start.sh would start it. The entrypoint execs into tini through `env -u`,
    # so PID 1 is scrubbed too and the secret is not left in /proc/1/environ.
    ! "${in_worker[@]}" grep -qzE '^(JUPYTER_PASSWORD|JUPYTER_DISABLE_AUTH)=' /proc/1/environ ||
        fail "the worker's CMD inherited the Jupyter env"
    pass "worker CMD runs without the Jupyter env"

    docker run -d --name "$run_id-head" --hostname node-0 --ip "$HEAD_IP" "${topo[@]}" \
        --add-host "node-0:$HEAD_IP" --add-host "node-1:$WORKER_IP" -e NODE_RANK=0 \
        -e RAY_DASHBOARD_PASSWORD="$TOKEN" -e JUPYTER_PASSWORD="$HEAD_JUPYTER_PASSWORD" \
        "$image" sleep infinity > /dev/null
    wait_for "head /api/gcs_healthz success" 180 head_healthy
    pass "head /api/gcs_healthz reports success over the bridge"

    # Add the now-running head to the worker's membership.
    "${in_worker[@]}" sh -c "echo '$HEAD_IP node-0' >> /etc/hosts"

    wait_for "both nodes ALIVE" 180 both_alive
    pass "State API lists both nodes ALIVE at $HEAD_IP and $WORKER_IP"

    local ip
    for ip in "$HEAD_IP" "$WORKER_IP"; do
        wait_for "ray_* metrics on $ip:$METRICS_PORT" 60 serves_ray_metrics "$ip"
    done
    pass "both nodes serve Ray metrics on $METRICS_PORT"

    # 5. Token auth on the dashboard API (/api/version is not a public path).
    local code
    mode=$("${in_worker[@]}" curl -fsS "http://$HEAD_IP:$DASHBOARD_PORT/api/authentication_mode") ||
        fail "the dashboard's authentication mode is unreadable"
    [[ "$mode" == *'"token"'* ]] || fail "the dashboard does not report token authentication: $mode"
    code=$(dash_code /api/version)
    [[ "$code" == 401 ]] || fail "no token: want 401, got $code"
    code=$(dash_code /api/version -H "Authorization: Bearer $HEAD_JUPYTER_PASSWORD")
    [[ "$code" == 403 ]] || fail "wrong token (JUPYTER_PASSWORD over RAY_DASHBOARD_PASSWORD?): want 403, got $code"
    code=$(dash_code /api/version -H "Authorization: Bearer $TOKEN")
    [[ "$code" == 200 ]] || fail "bearer token: want 200, got $code"
    "${in_worker[@]}" curl -fsS -o /dev/null -D /tmp/auth-headers -X POST -H "Authorization: Bearer $TOKEN" \
        "http://$HEAD_IP:$DASHBOARD_PORT/api/authenticate" || fail "/api/authenticate rejected the token"
    "${in_worker[@]}" grep -qi 'set-cookie: ray-authentication-token=' /tmp/auth-headers ||
        fail "/api/authenticate set no session cookie"
    code=$(dash_code /api/version -H "Cookie: ray-authentication-token=$TOKEN")
    [[ "$code" == 200 ]] || fail "session cookie: want 200, got $code"
    pass "dashboard API: 401 without a token, 403 with a wrong one, 200 with the bearer token or session cookie"

    # The dashboard agent serves job submission on every node, so it must
    # refuse an unauthenticated submit too (Ray >= 2.54). Never a 2xx: a
    # wrong answer here would run the entrypoint as a job.
    code=$("${in_worker[@]}" curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
        -d '{"entrypoint": "true"}' "http://$HEAD_IP:$AGENT_PORT/api/job_agent/jobs/")
    [[ "$code" == 401 ]] || fail "agent job submission without a token: want 401, got $code"
    code=$("${in_worker[@]}" curl -s -o /dev/null -w '%{http_code}' "http://$HEAD_IP:$AGENT_PORT/api/healthz")
    [[ "$code" == 200 ]] || fail "agent /api/healthz: want 200 (public), got $code"
    pass "dashboard agent ($AGENT_PORT): job submission needs the token, health stays public"

    # The browser front door: nginx on 8266 turns ?token= into that cookie.
    # The head's CMD is `sleep infinity`, so start nginx as /start.sh would.
    docker exec "$run_id-head" nginx || fail "nginx did not start on the head"
    "${in_worker[@]}" curl -sS -o /dev/null -D /tmp/front-headers "http://$HEAD_IP:$FRONT_PORT/?token=$TOKEN" ||
        fail "the dashboard front door ($FRONT_PORT) is unreachable"
    "${in_worker[@]}" grep -qi '^HTTP/1.1 302' /tmp/front-headers || fail "?token= was not redirected"
    "${in_worker[@]}" grep -qi '^location: /\s*$' /tmp/front-headers || fail "?token= did not redirect to a token-free URL"
    "${in_worker[@]}" grep -qi "^set-cookie: ray-authentication-token=$TOKEN;" /tmp/front-headers ||
        fail "?token= set no session cookie"
    code=$("${in_worker[@]}" curl -s -o /dev/null -w '%{http_code}' -H "Cookie: ray-authentication-token=$TOKEN" \
        "http://$HEAD_IP:$FRONT_PORT/api/version")
    [[ "$code" == 200 ]] || fail "front door with the cookie: want 200, got $code"
    code=$("${in_worker[@]}" curl -s -o /dev/null -w '%{http_code}' "http://$HEAD_IP:$FRONT_PORT/api/version")
    [[ "$code" == 401 ]] || fail "front door without a token: want 401, got $code"
    pass "dashboard front door: ?token= becomes Ray's session cookie, and Ray still checks it"

    # The redirect keeps the path percent-encoded, so an encoded CR/LF can't
    # add a header, and a path a browser would read as another host goes to /.
    "${in_worker[@]}" curl -sS --path-as-is -o /dev/null -D /tmp/front-headers \
        "http://$HEAD_IP:$FRONT_PORT/%0d%0aX-Injected:%201?token=$TOKEN" || fail "the front door refused an encoded CR/LF"
    if "${in_worker[@]}" grep -qi '^x-injected' /tmp/front-headers; then
        fail "an encoded CR/LF in the path added a response header"
    fi
    "${in_worker[@]}" grep -qi '^location: /%0d%0aX-Injected:%201\s*$' /tmp/front-headers ||
        fail "the front door did not keep an encoded path encoded"
    local path location
    for path in '//example.invalid/' '/\example.invalid/'; do
        location=$("${in_worker[@]}" curl -sS --path-as-is -o /dev/null -w '%{redirect_url}' \
            "http://$HEAD_IP:$FRONT_PORT$path?token=$TOKEN")
        [[ "$location" == "http://$HEAD_IP:$FRONT_PORT/" ]] || fail "$path?token= redirected off-site: $location"
    done
    pass "dashboard front door: the redirect can't inject a header or leave the host"

    # A worker has no dashboard behind its front door, so it stays closed.
    "${in_worker[@]}" nginx || fail "nginx did not start on the worker"
    code=$("${in_worker[@]}" curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$FRONT_PORT/?token=$TOKEN")
    [[ "$code" == 403 ]] || fail "worker front door: want 403, got $code"
    pass "dashboard front door stays closed on a worker"

    # On Runpod, a login at / bounces through Grafana's token proxy (8889) to
    # sign in the Metrics tab's panels; a deep link keeps its path. The bounce
    # carries the token, so it goes only to this pod's 8889, and only when the
    # link was opened on this pod's 8266: X-Forwarded-Host, which the Runpod
    # proxy sets, must name it. A template's env can set RUNPOD_POD_ID and
    # RUNPOD_PROXY_BASE, so neither alone decides.
    local bounce="https://abc123-8889.proxy.runpod.net/runpod-login?token=$TOKEN"
    expect_front_door "$image" RUNPOD_POD_ID=abc123 << EOF
this pod's 8266 bounces through Grafana's login|abc123-8266.proxy.runpod.net|/|$bounce
a port on this pod's host still bounces|abc123-8266.proxy.runpod.net:443|/|$bounce
a proxy appended after this pod's host still bounces|abc123-8266.proxy.runpod.net, 10.0.0.1|/|$bounce
a deep link keeps its path|abc123-8266.proxy.runpod.net|/jobs|/jobs
env naming another pod (opened as xyz789) gets no bounce|xyz789-8266.proxy.runpod.net|/|/
a path that spells this pod's host gets no bounce|xyz789-8266.proxy.runpod.net|/%20abc123-8266.proxy.runpod.net,|/%20abc123-8266.proxy.runpod.net,
a host that only starts with this pod's gets no bounce|abc123-8266.proxy.runpod.net.evil.example|/|/
a host that only ends with this pod's gets no bounce|evil-abc123-8266.proxy.runpod.net|/|/
the other Runpod proxy gets no bounce|abc123-8266.dev-proxy.runpod.net|/|/
no X-Forwarded-Host gets no bounce||/|/
EOF
    expect_front_door "$image" RUNPOD_POD_ID=abc123 RUNPOD_PROXY_BASE=example.invalid << EOF
a proxy base that isn't Runpod's gets no bounce|abc123-8266.example.invalid|/|/
EOF
    expect_front_door "$image" RUNPOD_POD_ID=abc123 RUNPOD_PROXY_BASE=dev-proxy.runpod.net << EOF
the dev proxy bounces to the dev proxy|abc123-8266.dev-proxy.runpod.net|/|https://abc123-8889.dev-proxy.runpod.net/runpod-login?token=$TOKEN
EOF
    expect_front_door "$image" 'RUNPOD_POD_ID=abc123.example.invalid/x' << EOF
a pod id that isn't one gets no bounce|abc123.example.invalid/x-8266.proxy.runpod.net|/|/
EOF

    # 6. Rejoin. The worker isn't restarted: its own loop must bring it into
    # the new cluster.
    docker restart "$run_id-head" > /dev/null
    wait_for "head /api/gcs_healthz success after restart" 180 head_healthy
    wait_for "worker noticing its raylet exited" 300 worker_rejoining
    wait_for "both nodes ALIVE in the restarted head" 180 both_alive
    pass "worker rejoins a restarted head without a restart of its own"

    cleanup
}

for image in "$@"; do
    check_image "$image"
done
echo "all checks passed"

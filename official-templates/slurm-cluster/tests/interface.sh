#!/usr/bin/env bash
# CPU-only interface test. Forms a real two-node Slurm cluster from Runpod's
# fixed topology env and mounted secret; no Runpod account or GPU is needed.
# Usage: tests/interface.sh <image-ref> [<image-ref>...]
set -euo pipefail

fail() {
    echo "FAIL: $*" >&2
    exit 1
}
pass() { echo "ok: $*"; }

[[ $# -gt 0 ]] || fail "usage: $0 <image-ref> [<image-ref>...]"

run_id="slurminterface-$$"
work=$(mktemp -d)
cleanup() {
    docker rm -f "$run_id-controller" "$run_id-compute" > /dev/null 2>&1 || true
    docker network rm "$run_id" > /dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

wait_for() { # <description> <timeout seconds> <command...>
    local what=$1 timeout=$2
    shift 2
    for _ in $(seq 1 "$timeout"); do
        "$@" > /dev/null 2>&1 && return 0
        sleep 1
    done
    docker logs "$run_id-controller" 2>&1 | tail -n 50 >&2 || true
    docker logs "$run_id-compute" 2>&1 | tail -n 50 >&2 || true
    fail "$what not reached within ${timeout}s"
}

write_secret() {
    mkdir -p "$1"
    printf '0123456789abcdef0123456789abcdef-cluster-secret' > "$1/munge.key"
}

controller_ready() {
    docker exec "$run_id-controller" supervisorctl status slurmctld slurmd munged |
        grep -c RUNNING | grep -q '^3$'
}

both_nodes_idle() {
    local nodes
    nodes=$(docker exec "$run_id-controller" sinfo -N -h -o '%N %T') &&
        grep -q '^node-0 idle' <<< "$nodes" && grep -q '^node-1 idle' <<< "$nodes"
}

check_image() {
    local image=$1
    echo "=== $image"

    local label entrypoint plain
    label=$(docker image inspect -f '{{index .Config.Labels "com.runpod.slurm-cluster"}}' "$image")
    [[ "$label" == true ]] || fail "capability label is '$label', want true"
    entrypoint=$(docker image inspect -f '{{json .Config.Entrypoint}}' "$image")
    [[ "$entrypoint" == '["/opt/runpod/slurm/entrypoint"]' ]] || fail "wrong ENTRYPOINT: $entrypoint"
    pass "capability label and entrypoint"

    plain=$(docker run --rm "$image" bash -c 'test ! -e /var/run/munge/munged.pid && echo plain' | tail -n 1) ||
        fail "ordinary pod command failed"
    [[ "$plain" == plain ]] || fail "an ordinary pod started munge or did not run its CMD: $plain"
    pass "no NODE_ROLE runs the CMD without Slurm"

    local out
    if out=$(docker run --rm -e NODE_ROLE=SLURM_OTHER "$image" true 2>&1); then
        fail "unknown role was accepted"
    fi
    grep -q 'not SLURM_CONTROLLER or SLURM_COMPUTE' <<< "$out" || fail "unknown role error is unclear: $out"
    if out=$(docker run --rm -e NODE_ROLE=SLURM_COMPUTE "$image" true 2>&1); then
        fail "missing cluster id and secret were accepted"
    fi
    grep -q 'RUNPOD_CLUSTER_ID is required' <<< "$out" || fail "missing-key error is unclear: $out"
    pass "invalid role and missing key fail closed"

    local topology=(
        -e RUNPOD_SLURM_NODES='node-[0-1]'
        -e RUNPOD_SLURM_CPUS=2
        -e RUNPOD_SLURM_SOCKETS=1
        -e RUNPOD_SLURM_CORES_PER_SOCKET=2
        -e RUNPOD_SLURM_THREADS_PER_CORE=1
        -e RUNPOD_SLURM_REAL_MEMORY_MIB=1024
        -e RUNPOD_SLURM_CGROUP_V2=0
        -e RUNPOD_GPU_COUNT=0
    )

    write_secret "$work/short"
    printf short > "$work/short/munge.key"
    if out=$(docker run --rm -e NODE_ROLE=SLURM_COMPUTE \
        -v "$work/short/munge.key:/run/runpod/slurm/munge.key:ro" \
        "$image" true 2>&1); then
        fail "short cluster secret was accepted"
    fi
    grep -q 'munge needs 32 to 1024' <<< "$out" || fail "short-key error is unclear: $out"
    pass "invalid mounted secret is refused"

    write_secret "$work/invalid"
    if out=$(docker run --rm -e NODE_ROLE=SLURM_COMPUTE \
        -v "$work/invalid/munge.key:/run/runpod/slurm/munge.key:ro" \
        "${topology[@]}" -e 'RUNPOD_SLURM_NODES=node-[1-2]' "$image" true 2>&1); then
        fail "invalid node inventory was accepted"
    fi
    grep -q 'RUNPOD_SLURM_NODES' <<< "$out" || fail "invalid inventory error is unclear: $out"
    if out=$(docker run --rm -e NODE_ROLE=SLURM_COMPUTE \
        -v "$work/invalid/munge.key:/run/runpod/slurm/munge.key:ro" \
        "${topology[@]}" -e RUNPOD_SLURM_CPUS=3 "$image" true 2>&1); then
        fail "inconsistent CPU topology was accepted"
    fi
    grep -q 'Slurm CPU topology is inconsistent' <<< "$out" || fail "inconsistent topology error is unclear: $out"
    if out=$(docker run --rm -e NODE_ROLE=SLURM_COMPUTE \
        -v "$work/invalid/munge.key:/run/runpod/slurm/munge.key:ro" \
        "${topology[@]}" -e RUNPOD_SLURM_CGROUP_V2=2 "$image" true 2>&1); then
        fail "out-of-range cgroup selection was accepted"
    fi
    grep -q 'outside 0-1' <<< "$out" || fail "cgroup selection error is unclear: $out"
    pass "malformed topology is rejected before daemon startup"

    docker network create --subnet 172.32.250.0/24 "$run_id" > /dev/null
    write_secret "$work/controller"
    write_secret "$work/compute"
    # Start the compute first: supervisor and its CMD must come up independently
    # of the controller, just as they must on Runpod.
    docker run -d --name "$run_id-compute" --hostname node-1 --ip 172.32.250.11 --network "$run_id" \
        --add-host node-0:172.32.250.10 --add-host node-1:172.32.250.11 \
        -e NODE_ROLE=SLURM_COMPUTE -e RUNPOD_CLUSTER_ID=interface-test \
        -v "$work/compute/munge.key:/run/runpod/slurm/munge.key:ro" \
        "${topology[@]}" "$image" sleep infinity > /dev/null
    docker run -d --name "$run_id-controller" --hostname node-0 --ip 172.32.250.10 --network "$run_id" \
        --add-host node-0:172.32.250.10 --add-host node-1:172.32.250.11 \
        -e NODE_ROLE=SLURM_CONTROLLER -e RUNPOD_CLUSTER_ID=interface-test \
        -v "$work/controller/munge.key:/run/runpod/slurm/munge.key:ro" \
        "${topology[@]}" "$image" sleep infinity > /dev/null

    wait_for "controller, slurmd and munged supervised" 90 controller_ready
    wait_for "both nodes idle" 120 both_nodes_idle
    pass "two nodes form from fixed topology env and a mounted secret"

    local hosts
    hosts=$(docker exec "$run_id-controller" srun -N2 hostname | sort -u | tr '\n' ' ')
    [[ "$hosts" == 'node-0 node-1 ' ]] || fail "srun -N2 hostname returned '$hosts'"
    pass "srun executes on both nodes"

    [[ $(docker exec "$run_id-controller" stat -c %a /etc/munge/munge.key) == 400 ]] ||
        fail "munge key is not mode 0400"
    docker exec "$run_id-controller" pgrep -f '^sleep infinity$' > /dev/null ||
        fail "the controller CMD is not running beside the daemons"
    docker exec "$run_id-compute" pgrep -f '^sleep infinity$' > /dev/null ||
        fail "the compute CMD is not running beside the daemons"
    local cmd_pid supervisor_pid cmd_pgid supervisor_pgid
    cmd_pid=$(docker exec "$run_id-controller" pgrep -f '^sleep infinity$' | head -n 1)
    supervisor_pid=$(docker exec "$run_id-controller" pgrep -f 'supervisord -n -c /etc/supervisor/supervisord.conf' | head -n 1)
    cmd_pgid=$(docker exec "$run_id-controller" ps -o pgid= -p "$cmd_pid" | tr -d ' ')
    supervisor_pgid=$(docker exec "$run_id-controller" ps -o pgid= -p "$supervisor_pid" | tr -d ' ')
    [[ -n "$cmd_pgid" && "$cmd_pgid" == "$supervisor_pgid" ]] ||
        fail "CMD pgid '$cmd_pgid' and supervisord pgid '$supervisor_pgid' differ; tini cannot signal both"
    ! docker logs "$run_id-controller" 2>&1 | grep -q 'apt-get' || fail "entrypoint installed packages at boot"
    pass "secret permissions, shared signal group, CMD handoff, and no runtime package install"

    cleanup
}

for image in "$@"; do
    check_image "$image"
done
echo "interface: all checks passed"

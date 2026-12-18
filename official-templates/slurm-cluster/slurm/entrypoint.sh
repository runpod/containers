#!/usr/bin/env bash
# Supported Slurm cluster image entrypoint.
# Runpod provides NODE_ROLE and fixed topology env; an optional cluster secret
# is mounted as a file. Everything else — Slurm, generated and static config,
# munge and process supervision — belongs to this image.
set -euo pipefail

readonly MUNGE_KEY=/etc/munge/munge.key
readonly CLUSTER_SECRET=/run/runpod/slurm/munge.key
readonly SUPERVISOR_CONF=/etc/supervisor/supervisord.conf

log() { echo "[slurm-entrypoint] $*"; }
die() {
    echo "[slurm-entrypoint] error: $*" >&2
    exit 1
}

[[ $# -gt 0 ]] || set -- /start.sh

# The image remains useful as an ordinary pod image. Only Runpod's Slurm roles
# opt into starting daemons.
if [[ -z "${NODE_ROLE:-}" ]]; then
    exec /usr/bin/tini -s -g -- /opt/runpod/nvidia-init "$@"
fi

case "$NODE_ROLE" in
    SLURM_CONTROLLER) export START_SLURMCTLD=true ;;
    SLURM_COMPUTE) export START_SLURMCTLD=false ;;
    *) die "NODE_ROLE '$NODE_ROLE' is not SLURM_CONTROLLER or SLURM_COMPUTE" ;;
esac
export START_SLURMD=true

for command in munged munge unmunge slurmd supervisord; do
    command -v "$command" > /dev/null 2>&1 || die "$command is missing; use the supported image without replacing its Slurm packages"
done

if [[ -n "${SLURM_CLUSTER_SLURM_VERSION:-}" ]]; then
    installed=$(slurmd -V 2> /dev/null | awk '{print $2}')
    [[ "$installed" == "$SLURM_CLUSTER_SLURM_VERSION" ]] ||
        log "warn: Slurm $installed is installed but this image supports $SLURM_CLUSTER_SLURM_VERSION; keep every node on one compatible version"
fi

log "preparing munge and Slurm state (role $NODE_ROLE)"
for dir in /var/log/munge /var/lib/munge /etc/munge /var/run/munge /run/munge; do
    mkdir -p "$dir"
    chown -R munge:munge "$dir"
    chmod -R 755 "$dir"
done
for dir in /var/spool/slurmctld /var/spool/slurmd /var/log/slurm; do
    mkdir -p "$dir"
    chown -R slurm:slurm "$dir"
    chmod -R 755 "$dir"
done

# A random per-cluster secret is mounted as a file so it is not inherited by
# jobs or exposed by docker inspect. Older clusters derive the legacy key from
# their public cluster id until recreated; never fall back when a mount exists.
if [[ -f "$CLUSTER_SECRET" ]]; then
    secret_bytes=$(wc -c < "$CLUSTER_SECRET")
    ((secret_bytes >= 32 && secret_bytes <= 1024)) || die "the mounted cluster secret is $secret_bytes bytes; munge needs 32 to 1024"
    cat "$CLUSTER_SECRET" > "$MUNGE_KEY"
    log "using the mounted cluster munge secret"
else
    [[ -n "${RUNPOD_CLUSTER_ID:-}" ]] || die "RUNPOD_CLUSTER_ID is required to derive the legacy munge key when no cluster secret is mounted"
    printf %s "$RUNPOD_CLUSTER_ID" | sha256sum | awk '{print $1}' > "$MUNGE_KEY"
    log "warn: no cluster secret mounted; deriving the legacy munge key from the public cluster id"
fi
chmod 400 "$MUNGE_KEY"
chown munge:munge "$MUNGE_KEY"

# Render all dynamic config from the fixed topology env. No externally written
# Slurm config is mounted. Values are validated as data, never evaluated.
require_uint() { # <variable> <minimum> <maximum>
    local name=$1 minimum=$2 maximum=$3 value=${!1:-}
    [[ "$value" =~ ^[0-9]{1,13}$ ]] || die "$name '$value' is not a non-negative integer"
    value=$((10#$value))
    ((value >= minimum && value <= maximum)) || die "$name '$value' is outside $minimum-$maximum"
    printf -v "$name" '%d' "$value"
}

require_uint RUNPOD_SLURM_CPUS 1 1048576
require_uint RUNPOD_SLURM_SOCKETS 1 1048576
require_uint RUNPOD_SLURM_CORES_PER_SOCKET 1 1048576
require_uint RUNPOD_SLURM_THREADS_PER_CORE 1 1048576
require_uint RUNPOD_SLURM_REAL_MEMORY_MIB 1 1099511627776
require_uint RUNPOD_SLURM_CGROUP_V2 0 1
require_uint RUNPOD_GPU_COUNT 0 1024

[[ "${RUNPOD_SLURM_NODES:-}" =~ ^node-(0|\[0-[1-9][0-9]*\])$ ]] ||
    die "RUNPOD_SLURM_NODES '${RUNPOD_SLURM_NODES:-}' is not node-0 or node-[0-N]"
((RUNPOD_SLURM_SOCKETS * RUNPOD_SLURM_CORES_PER_SOCKET * RUNPOD_SLURM_THREADS_PER_CORE == RUNPOD_SLURM_CPUS)) ||
    die "Slurm CPU topology is inconsistent: Sockets*CoresPerSocket*ThreadsPerCore must equal CPUs"

proctrack=proctrack/linuxproc
task=task/none
jobacct=jobacct_gather/none
select_params=CR_Core
def_mem=''
if ((RUNPOD_SLURM_CGROUP_V2)); then
    proctrack=proctrack/cgroup
    task=task/cgroup
    jobacct=jobacct_gather/cgroup
    select_params=CR_Core_Memory
    def_mem=$((RUNPOD_SLURM_REAL_MEMORY_MIB / RUNPOD_SLURM_CPUS))
    ((def_mem >= 1)) || def_mem=1
fi
cat > /etc/slurm/runpod.conf << EOF
ProctrackType=$proctrack
TaskPlugin=$task
JobAcctGatherType=$jobacct
SelectTypeParameters=$select_params
${def_mem:+DefMemPerCPU=$def_mem}
NodeName=$RUNPOD_SLURM_NODES CPUs=$RUNPOD_SLURM_CPUS Sockets=$RUNPOD_SLURM_SOCKETS CoresPerSocket=$RUNPOD_SLURM_CORES_PER_SOCKET ThreadsPerCore=$RUNPOD_SLURM_THREADS_PER_CORE RealMemory=$RUNPOD_SLURM_REAL_MEMORY_MIB Gres=gpu:$RUNPOD_GPU_COUNT State=UNKNOWN
PartitionName=gpu Nodes=$RUNPOD_SLURM_NODES Default=YES MaxTime=INFINITE State=UP
EOF
if ((RUNPOD_SLURM_CGROUP_V2)); then
    cat > /etc/slurm/cgroup.conf << 'EOF'
CgroupPlugin=cgroup/v2
IgnoreSystemd=yes
IgnoreSystemdOnFailure=yes
ConstrainCores=yes
ConstrainRAMSpace=yes
ConstrainDevices=no
EOF
else
    printf 'CgroupPlugin=cgroup/v1\n' > /etc/slurm/cgroup.conf
fi
if ((RUNPOD_GPU_COUNT)); then
    printf 'Name=gpu File=/dev/nvidia[0-%d]\n' "$((RUNPOD_GPU_COUNT - 1))" > /etc/slurm/gres.conf
else
    : > /etc/slurm/gres.conf
fi

# Move container processes out of the cgroup root so Slurm can create job
# cgroups below it. The supported image's Slurm has IgnoreSystemd, so no
# runtime version probe or package fallback is needed here.
setup_cgroup_v2() {
    [[ "$(stat -fc %T /sys/fs/cgroup 2> /dev/null)" == cgroup2fs ]] || return 1
    mkdir -p /sys/fs/cgroup/init || return 1
    local controllers='+cpuset +cpu +memory +pids' attempt pid
    for attempt in {1..50}; do
        while read -r pid; do
            echo "$pid" > /sys/fs/cgroup/init/cgroup.procs 2> /dev/null
        done < /sys/fs/cgroup/cgroup.procs
        if echo "$controllers" > /sys/fs/cgroup/cgroup.subtree_control 2> /dev/null; then
            mkdir -p /sys/fs/cgroup/system.slice &&
                echo "$controllers" > /sys/fs/cgroup/system.slice/cgroup.subtree_control
            return
        fi
        sleep 0.2
    done
    echo "cgroup setup: processes kept starting in the container's root cgroup after $attempt attempts"
    return 1
}

# If the delegated cgroup cannot be prepared, preserve a working cluster with
# PID tracking and no job limits. Rewrite the bind-mounted files in place:
# sed -i would try to replace the mount point and fail.
use_pid_tracking() {
    local conf
    conf=$(sed -e 's|^ProctrackType=.*|ProctrackType=proctrack/linuxproc|' \
        -e 's|^TaskPlugin=.*|TaskPlugin=task/none|' \
        -e 's|^JobAcctGatherType=.*|JobAcctGatherType=jobacct_gather/none|' \
        -e 's|^SelectTypeParameters=.*|SelectTypeParameters=CR_Core|' \
        -e '/^DefMemPerCPU=/d' \
        /etc/slurm/runpod.conf) && printf '%s\n' "$conf" > /etc/slurm/runpod.conf
    printf '# Cgroup configuration generated for Instant Cluster\nCgroupPlugin=cgroup/v1\n' > /etc/slurm/cgroup.conf
}

if ((RUNPOD_SLURM_CGROUP_V2)); then
    if setup_cgroup_v2; then
        log "Slurm jobs are limited to their allocated CPUs and memory (cgroup v2)"
    else
        log "warn: could not set up cgroups for Slurm jobs; jobs run without CPU and memory limits"
        use_pid_tracking
    fi
fi

# Supervisord owns munged, slurmctld and slurmd. Keep it foreground in this
# process group: after the exec, tini -g delivers a pod stop to both the CMD
# and supervisord, which drains its processes. The inherited /start.sh later
# reuses this same instance for monitoring.
if supervisorctl status > /dev/null 2>&1; then
    supervisorctl update
else
    supervisord -n -c "$SUPERVISOR_CONF" &
fi

log "waiting for munge"
for _ in $(seq 1 60); do
    if munge -n | unmunge > /dev/null 2>&1; then
        log "munge is ready; Slurm daemons are supervised; handing off to the container command"
        exec /usr/bin/tini -s -g -- /opt/runpod/nvidia-init "$@"
    fi
    sleep 1
done
die "munge did not become ready within 60s; see /var/log/supervisor/munged.err"

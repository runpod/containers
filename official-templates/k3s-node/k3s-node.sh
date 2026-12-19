#!/bin/sh
# Entrypoint for the k3s node image. Wraps `k3s agent` so the kubelet advertises only what the
# Runpod pod may use.
#
# The kubelet reads the host's /proc, so inside a pod it always sees the whole machine. Under
# sysbox, the pod's own cgroup limits are visible at /sys/fs/cgroup (on cgroup v1, the memory limit
# only; see below). This script reserves the part of the host above those limits in the kubelet. A
# pod that owns its host has no limits ("max"), and then only the headroom below is reserved.
set -eu

# Headroom for the kubelet, containerd and the Runpod daemon.
RESERVE_CPU_M="${K3S_NODE_RESERVE_CPU_M:-500}"
RESERVE_MEM_MI="${K3S_NODE_RESERVE_MEM_MI:-1024}"
CG=/sys/fs/cgroup

# cpuset_count "0-3,8,10-11" prints 7.
cpuset_count() {
  echo "$1" | tr ',' '\n' | awk -F- 'NF { n += (NF == 2 ? $2 - $1 + 1 : 1) } END { print n + 0 }'
}

# is_ipv4_cidr "10.43.0.0/16" succeeds: four octets from 0 to 255, without leading zeros (which
# some tools read as octal), and a prefix from 0 to 32. The case keeps a newline away from grep,
# which would match each line on its own.
is_ipv4_cidr() {
  case $1 in '' | *[!0-9./]*) return 1 ;; esac
  octet='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
  printf '%s\n' "$1" | grep -Eqx "($octet\.){3}$octet/(3[0-2]|[12]?[0-9])"
}

if [ "${1:-}" = agent ]; then
  host_cpu_m=$(( $(grep -c '^processor' /proc/cpuinfo) * 1000 ))
  host_mem_mi=$(( $(awk '/^MemTotal:/ { print $2 }' /proc/meminfo) / 1024 ))

  # cgroup v2 has one tree with cpu.max and memory.max. v1 has one tree per controller; there "no
  # limit" is a quota of -1, or a memory limit above the host's memory.
  if [ "$(stat -fc %T "$CG")" = cgroup2fs ]; then
    cgroup_v1=false
    quota=max period=100000
    if [ -r "$CG/cpu.max" ]; then read -r quota period < "$CG/cpu.max"; fi
    cpuset_file=$CG/cpuset.cpus.effective
    mem_file=$CG/memory.max
  else
    cgroup_v1=true
    quota=$(cat "$CG/cpu,cpuacct/cpu.cfs_quota_us" 2>/dev/null || echo -1)
    period=$(cat "$CG/cpu,cpuacct/cpu.cfs_period_us" 2>/dev/null || echo 100000)
    if [ "$quota" -lt 0 ]; then quota=max; fi
    cpuset_file=$CG/cpuset/cpuset.effective_cpus
    mem_file=$CG/memory/memory.limit_in_bytes
  fi

  limit_cpu_m=$host_cpu_m
  if [ "$quota" != max ]; then limit_cpu_m=$(( quota * 1000 / period )); fi
  if [ -r "$cpuset_file" ]; then
    cpuset_m=$(( $(cpuset_count "$(cat "$cpuset_file")") * 1000 ))
    if [ "$cpuset_m" -gt 0 ] && [ "$cpuset_m" -lt "$limit_cpu_m" ]; then limit_cpu_m=$cpuset_m; fi
  fi

  limit_mem_mi=$host_mem_mi
  if [ -r "$mem_file" ] && [ "$(cat "$mem_file")" != max ]; then
    mem_file_mi=$(( $(cat "$mem_file") / 1048576 ))
    if [ "$mem_file_mi" -lt "$host_mem_mi" ]; then limit_mem_mi=$mem_file_mi; fi
  fi

  cpu_m=$RESERVE_CPU_M
  mem_mi=$RESERVE_MEM_MI
  if [ "$limit_cpu_m" -lt "$host_cpu_m" ]; then cpu_m=$(( cpu_m + host_cpu_m - limit_cpu_m )); fi
  if [ "$limit_mem_mi" -lt "$host_mem_mi" ]; then mem_mi=$(( mem_mi + host_mem_mi - limit_mem_mi )); fi

  shift
  set -- agent --kubelet-arg="system-reserved=cpu=${cpu_m}m,memory=${mem_mi}Mi" "$@"
  echo "k3s-node: host cpu=${host_cpu_m}m mem=${host_mem_mi}Mi, pod limit cpu=${limit_cpu_m}m mem=${limit_mem_mi}Mi, system-reserved cpu=${cpu_m}m memory=${mem_mi}Mi" >&2

  # cgroup v1: the kubelet refuses to start unless fail-cgroupv1=false. Under sysbox, the pod's CPU
  # quota sits on a parent cgroup the node cannot see (so limit_cpu_m above is the host's), and v1
  # rejects a child quota above it ("cpu.cfs_quota_us: invalid argument"): every k8s pod with a
  # higher CPU limit fails to start. So the kubelet sets no CFS quotas: CPU limits are not enforced
  # per k8s pod, while CPU requests (cpu.shares) and the Runpod pod's own quota still apply.
  if [ "$cgroup_v1" = true ]; then
    shift
    set -- agent --kubelet-arg=fail-cgroupv1=false --kubelet-arg=cpu-cfs-quota=false "$@"
    echo "k3s-node: cgroup v1: kubelet fail-cgroupv1=false, cpu-cfs-quota=false" >&2
  fi
fi

# A K8S node pod starts before its control plane exists. It gets K3S_TOKEN, WG_ENDPOINT (the
# control plane's API address), WG_PRIVATE_KEY and WG_SERVER_KEYS once the control plane is up;
# that pod edit restarts it. Until then it waits, instead of crash-looping without a server.
# K3S_URL without WG_ENDPOINT joins without the tunnel (local testing).
if [ "${1:-}" = agent ] && { [ -z "${K3S_TOKEN:-}" ] || [ -z "${K3S_URL:-}${WG_ENDPOINT:-}" ] \
    || { [ -n "${WG_ENDPOINT:-}" ] && { [ -z "${WG_PRIVATE_KEY:-}" ] || [ -z "${WG_SERVER_KEYS:-}" ]; }; }; }; then
  echo "k3s-node: waiting for control plane (K3S_TOKEN, WG_ENDPOINT, WG_PRIVATE_KEY, WG_SERVER_KEYS)" >&2
  exec sleep infinity
fi

# K3S_TOKEN is this pod's own bootstrap token in k3s's secure form, K10<CA hash>::<id>.<secret>:
# the agent checks the server's CA against the hash.
# The part after the last colon, "<id>.<secret>", feeds only the node password below; the CA hash
# stays out of it, so a CA rotation keeps the password. A bare token has no colon and stays as it
# is (local testing).
if [ "${1:-}" = agent ] && [ -n "${K3S_TOKEN:-}" ]; then
  NODE_SECRET="${K3S_TOKEN##*:}"
fi

# WireGuard to the servers: the agent tunnels to each server slot. Server slot <n> is at
# s<n>.<cluster host> (the host part of WG_ENDPOINT). The tunnel addresses follow from the slot
# and from NODE_RANK.
# The keys are this pod's own: WG_PRIVATE_KEY, and in WG_SERVER_KEYS the slots' public keys
# (base64, comma-separated, slot 0 first; their count is the slot count). Runpod sets both when
# the control plane is up. No key derives from a shared value, no pod holds the key of another
# node, and the servers admit only the keys of the live nodes.
# A slot that resolves to 127.0.0.1 has no server yet: no peer for it. A restarted server can get
# a new IP, and a slot can get a server later: so the peers are re-resolved every 5 s.
# The agent joins through the first server with a handshake (K3S_URL). Then it learns every
# server's tunnel address from the kubernetes endpoints and balances over them.
if [ "${1:-}" = agent ] && [ -n "${WG_ENDPOINT:-}" ]; then
  WG_HOST="${WG_ENDPOINT%:*}"
  WG_PORT="${WG_ENDPOINT##*:}"
  WG_MAX_NODES="${WG_MAX_NODES:-254}"
  case "${NODE_RANK:-}" in
    ''|*[!0-9]*) echo "k3s-node: NODE_RANK is not set" >&2; exit 1 ;;
  esac
  if [ "$NODE_RANK" -ge "$WG_MAX_NODES" ]; then
    echo "k3s-node: NODE_RANK $NODE_RANK: the servers admit ranks 0 to $((WG_MAX_NODES - 1))" >&2; exit 1
  fi
  WG_ADDRESS="10.200.0.$((2 + NODE_RANK))"
  # The keys live in /etc/wireguard: some hosts confine /usr/bin/wg with an AppArmor profile that,
  # under sysbox, also applies in this container, and allows only that directory.
  ( umask 077; mkdir -p /etc/wireguard && printf '%s\n' "$WG_PRIVATE_KEY" > /etc/wireguard/wg0.key ) || exit 1
  # Slots are positional, so an empty or malformed field must fail, not shift the later keys.
  slot=0
  rest="$WG_SERVER_KEYS,"
  while [ -n "$rest" ]; do
    key="${rest%%,*}"; rest="${rest#*,}"
    case "$key" in
      ''|*[!A-Za-z0-9+/=]*) echo "k3s-node: WG_SERVER_KEYS slot $slot is not a base64 key" >&2; exit 1 ;;
    esac
    printf '%s\n' "$key" > "/etc/wireguard/server-$slot.pub"
    slot=$((slot + 1))
  done
  WG_SERVERS=$slot
  ip link del wg0 2>/dev/null || true
  ip link add wg0 type wireguard
  wg set wg0 private-key /etc/wireguard/wg0.key
  ip addr add "$WG_ADDRESS/32" dev wg0
  ip link set wg0 up
  ip route replace 10.200.100.0/24 dev wg0
  peers() {  # one peer per slot that has a server; returns 0 once any peer is set
    any=1
    for slot in $(seq 0 $((WG_SERVERS - 1))); do
      name="s$slot.$WG_HOST"
      addr=$(getent hosts "$name" | awk '{print $1; exit}') || addr=
      if [ -n "$addr" ] && [ "$addr" != 127.0.0.1 ]; then
        wg set wg0 peer "$(cat "/etc/wireguard/server-$slot.pub")" endpoint "$name:$WG_PORT" \
          allowed-ips "10.200.100.$((1 + slot))/32" persistent-keepalive 25 && any=0
      fi
    done
    return "$any"
  }
  live_server() {  # the tunnel address of the first server with a handshake
    hs=$(wg show wg0 latest-handshakes) || return 1
    for slot in $(seq 0 $((WG_SERVERS - 1))); do
      ts=$(printf '%s\n' "$hs" | awk -v p="$(cat "/etc/wireguard/server-$slot.pub")" '$1 == p {print $2}')
      if [ "${ts:-0}" -gt 0 ]; then
        echo "10.200.100.$((1 + slot))"; return 0
      fi
    done
    return 1
  }
  until peers; do echo "k3s-node: waiting for a server in DNS ($WG_HOST)" >&2; sleep 2; done
  # Re-resolve while waiting too: a server task that is replaced during this wait has a new
  # public IP, and without the refresh the node would keep dialing the dead one forever.
  until SERVER=$(live_server) && [ -n "$SERVER" ]; do
    echo "k3s-node: waiting for a server handshake" >&2; sleep 2
    peers 2>/dev/null || :
  done
  export K3S_URL="${K3S_URL:-https://$SERVER:6443}"
  echo "k3s-node: wg0 $WG_ADDRESS -> $K3S_URL via s*.$WG_HOST:$WG_PORT" >&2
  ( while sleep 5; do peers 2>/dev/null || echo "k3s-node: no server in DNS ($WG_HOST)" >&2; done ) &
fi

# The node password: k3s stores a random one in /etc/rancher/node/password on the first join, and
# the server keeps it per node name (secret <node>.node-password.k3s). A recreated node pod (image
# bump, pod edit, host reboot) has a new container filesystem, so a new password, and the server
# rejects it ("Node password rejected"). Derive it from the token's secret part (NODE_SECRET) and
# NODE_RANK instead (PBKDF2-HMAC-SHA256): the same pod always presents the same password. If the
# derivation fails, the node does not start.
if [ "${1:-}" = agent ] && [ -n "${K3S_TOKEN:-}" ] && [ -n "${NODE_RANK:-}" ]; then
  (
    umask 077
    mkdir -p /etc/rancher/node || exit 1

    node_password=$(
      openssl kdf -keylen 32 \
        -kdfopt digest:SHA256 \
        -kdfopt "pass:$NODE_SECRET" \
        -kdfopt "salt:node-password-$NODE_RANK" \
        -kdfopt iter:600000 \
        PBKDF2
    ) || {
      printf '%s\n' 'k3s-node: failed to derive the node password' >&2
      exit 1
    }

    node_password=$(printf '%s' "$node_password" | tr -d '[:space:]:') || exit 1
    printf '%s\n' "$node_password" > /etc/rancher/node/password || exit 1
    chmod 600 /etc/rancher/node/password || exit 1
  ) || exit 1
fi

# The cluster network: when the host gives the node pod a private address between the nodes
# (NODE_ADDR, an address with a prefix length), the node registers with it, and flannel sends pod
# traffic over it: node to node directly, not through the server's tunnel. Without it, every node
# has the same container address, so the nodes cannot reach each other directly.
# That network is on ens1. NODE_ADDR may be an IP or a hostname. A hostname resolves to its first
# IPv4 address, retried for up to a minute, because the record may not exist yet at start.
if [ "${1:-}" = agent ] && [ -n "${NODE_ADDR:-}" ]; then
  node_host="${NODE_ADDR%/*}"
  node_iface=ens1
  tries=0
  until node_ip="$(getent ahostsv4 "$node_host" | awk '{ print $1; exit }')" && [ -n "$node_ip" ]; do
    tries=$((tries + 1))
    if [ "$tries" -ge 30 ]; then
      echo "k3s-node: NODE_ADDR $NODE_ADDR does not resolve" >&2; exit 1
    fi
    echo "k3s-node: waiting for NODE_ADDR $node_host to resolve" >&2; sleep 2
  done

  # flannel gives the k8s pods the MTU of the cluster network, which can be larger than the MTU
  # of the node's default route (eth0). A pod would then advertise a TCP MSS too large for the
  # internet path, and servers' full-sized replies would not reach it. The route-mtu CNI plugin
  # puts the MTU of the node's default route on each pod's default route. The service CIDR and
  # the cluster network get routes of their own, so traffic to them keeps the larger MTU (flannel
  # adds the pod CIDR itself). K3S_NODE_SERVICE_CIDR overrides k3s's default service CIDR.
  #
  # The routes in each k8s pod (all via the node's pod-subnet gateway, on the pod's eth0):
  #   default              mtu = the node's default route  set by route-mtu: the internet
  #   this node's pods     link MTU                         the kernel's link route
  #   pod CIDR             link MTU                         flannel: pods on other nodes
  #   service CIDR         link MTU                         ipam.routes below: services
  #   cluster network      link MTU                         ipam.routes below: the nodes
  # A route without an "mtu" uses the interface's MTU, so the cluster network's. Each end of a
  # connection inside the cluster advertises the larger MSS, while a connection to the internet
  # advertises one that fits the node's default route. The nodes' own routes need no change:
  # they only forward, and a forwarded SYN keeps the MSS the pod chose.
  cni_bin=/var/lib/rancher/k3s/data/cni
  cni_conf=/etc/rancher/k3s/flannel-cni.conflist
  mkdir -p "$cni_bin" /etc/rancher/k3s
  # k3s keeps plugins in this directory that are not its own symlinks.
  install -m 0755 /usr/local/lib/k3s-node/route-mtu "$cni_bin/route-mtu"
  node_net=$(ip -4 -o route show dev "$node_iface" proto kernel scope link)
  node_net=${node_net%%[[:space:]]*}
  # K3S_NODE_SERVICE_CIDR matches the server's --service-cidr, which is comma-separated on a
  # dual-stack cluster. Only its IPv4 CIDRs get a route: route-mtu changes only the IPv4 default
  # route. A bad value stops here, not at every pod's CNI ADD.
  routes=''
  cidrs="${K3S_NODE_SERVICE_CIDR:-10.43.0.0/16},"
  while [ -n "$cidrs" ]; do
    cidr=${cidrs%%,*}
    cidrs=${cidrs#*,}
    case $cidr in
      '' | *:*) ;;
      *) if is_ipv4_cidr "$cidr"; then routes="$routes${routes:+,}{\"dst\":\"$cidr\"}"; else cidr_bad=1; fi ;;
    esac
    if [ -n "${cidr_bad:-}" ]; then
      echo "k3s-node: K3S_NODE_SERVICE_CIDR has an invalid CIDR: '$cidr'" >&2; exit 1
    fi
  done
  if [ -z "$routes" ]; then
    echo "k3s-node: K3S_NODE_SERVICE_CIDR has no IPv4 CIDR: '$K3S_NODE_SERVICE_CIDR'" >&2; exit 1
  fi
  if [ -n "$node_net" ]; then routes="$routes,{\"dst\":\"$node_net\"}"; fi
  # The k3s default conflist, plus the routes and route-mtu.
  printf '%s\n' '{"name":"cbr0","cniVersion":"1.0.0","plugins":[' \
    "{\"type\":\"flannel\",\"ipam\":{\"routes\":[$routes]}," \
    '"delegate":{"hairpinMode":true,"forceAddress":true,"isDefaultGateway":true}},' \
    '{"type":"route-mtu"},' \
    '{"type":"portmap","capabilities":{"portMappings":true}},' \
    '{"type":"bandwidth","capabilities":{"bandwidth":true}}]}' > "$cni_conf"

  shift
  set -- agent --node-ip="$node_ip" --flannel-iface="$node_iface" --flannel-cni-conf="$cni_conf" "$@"
  echo "k3s-node: cluster network $node_ip on $node_iface, pod routes $routes" >&2
fi

exec /bin/k3s "$@"

"""The k3s-node route-mtu CNI plugin: it sets the MTU of a pod's default route.

The plugin is run with bash, with a stub `nsenter` first on PATH that records its arguments
instead of entering a network namespace. Every case passes "mtu" in the plugin's config, so
the host's own default route plays no part. The stub reports the pod link's MTU.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN = REPO_ROOT / "official-templates" / "k3s-node" / "route-mtu"

# `ip -o link show` prints a link line with STUB_LINK_MTU (default 8950) and exits STUB_LINK_RC.
# Any other command (the route change) is logged to STUB_LOG and exits STUB_RC.
STUB = """#!/bin/sh
if [ "$3" = -o ]; then
  [ "${STUB_LINK_RC:-0}" = 0 ] || { echo "Cannot find device" >&2; exit "$STUB_LINK_RC"; }
  echo "2: eth0@if7: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu ${STUB_LINK_MTU:-8950} qdisc noqueue"
  exit 0
fi
printf '%s\\n' "$*" > "$STUB_LOG"
[ -n "${STUB_STDERR:-}" ] && printf '%s\\n' "$STUB_STDERR" >&2
exit "${STUB_RC:-0}"
"""

PREV_DEFAULT = {
    "cniVersion": "1.0.0",
    "interfaces": [{"name": "eth0", "mac": "aa:bb:cc:dd:ee:ff", "mtu": 8950, "sandbox": "/ns"}],
    "ips": [{"interface": 0, "address": "192.0.2.18/24", "gateway": "192.0.2.1"}],
    "routes": [{"dst": "198.51.100.0/24"}, {"dst": "0.0.0.0/0", "gw": "192.0.2.1"}],
    "dns": {"search": ["a}b{c", 'q"x\\']},
}
PREV_NO_DEFAULT = {**PREV_DEFAULT, "routes": [{"dst": "198.51.100.0/24"}]}
PREV_NO_GATEWAY = {**PREV_DEFAULT, "ips": [{"interface": 0, "address": "192.0.2.18/24"}]}


def conf(prev=None, version="1.0.0", mtu=1400):
    c = {"cniVersion": version, "name": "cbr0", "type": "route-mtu"}
    if mtu is not None:
        c["mtu"] = mtu
    if prev is not None:
        c["prevResult"] = prev
    # libcni marshals a Go map, so the keys arrive sorted.
    return json.dumps(c, sort_keys=True)


CASES = [
    {
        "description": "ADD with a default route sets its MTU and passes prevResult on",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT),
        "expected": {
            "rc": 0,
            "stdout": PREV_DEFAULT,
            "nsenter": "--net=/var/run/netns/test ip -4 route change default via 192.0.2.1 dev eth0 mtu 1400",
        },
    },
    {
        "description": "the interface mtu inside prevResult is not taken for the plugin's own",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, mtu=1450),
        "expected": {
            "rc": 0,
            "stdout": PREV_DEFAULT,
            "nsenter": "--net=/var/run/netns/test ip -4 route change default via 192.0.2.1 dev eth0 mtu 1450",
        },
    },
    {
        "description": "ADD without a default route changes nothing",
        "command": "ADD",
        "stdin": conf(PREV_NO_DEFAULT),
        "expected": {"rc": 0, "stdout": PREV_NO_DEFAULT, "nsenter": None},
    },
    {
        "description": "ADD without prevResult is an invalid config",
        "command": "ADD",
        "stdin": conf(None),
        "expected": {"rc": 1, "code": 7, "nsenter": None},
    },
    {
        "description": "a default route without an IPv4 gateway is an invalid config",
        "command": "ADD",
        "stdin": conf(PREV_NO_GATEWAY),
        "expected": {"rc": 1, "code": 7, "nsenter": None},
    },
    {
        "description": "boundary: MTU 576 is accepted",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, mtu=576),
        "expected": {
            "rc": 0,
            "stdout": PREV_DEFAULT,
            "nsenter": "--net=/var/run/netns/test ip -4 route change default via 192.0.2.1 dev eth0 mtu 576",
        },
    },
    {
        "description": "boundary: MTU 575 is out of range",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, mtu=575),
        "expected": {"rc": 1, "code": 7, "nsenter": None},
    },
    {
        "description": "boundary: an MTU one below the link's is set",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, mtu=1449),
        "env": {"STUB_LINK_MTU": "1450"},
        "expected": {
            "rc": 0,
            "stdout": PREV_DEFAULT,
            "nsenter": "--net=/var/run/netns/test ip -4 route change default via 192.0.2.1 dev eth0 mtu 1449",
        },
    },
    {
        "description": "boundary: an MTU equal to the link's changes nothing",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, mtu=1450),
        "env": {"STUB_LINK_MTU": "1450"},
        "expected": {"rc": 0, "stdout": PREV_DEFAULT, "nsenter": None},
    },
    {
        "description": "an MTU above the link's is never set: the route is not raised",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, mtu=1500),
        "env": {"STUB_LINK_MTU": "1450"},
        "expected": {"rc": 0, "stdout": PREV_DEFAULT, "nsenter": None},
    },
    {
        "description": "a failing ip link show is reported",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT),
        "env": {"STUB_LINK_RC": "1"},
        "expected": {"rc": 1, "code": 11, "nsenter": None, "msg_contains": "Cannot find device"},
    },
    {
        "description": "a failing ip route change is reported with its stderr",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT),
        "env": {"STUB_RC": "2", "STUB_STDERR": 'RTNETLINK answers: "No such process"'},
        "expected": {
            "rc": 1,
            "code": 11,
            "msg_contains": 'RTNETLINK answers: \\"No such process\\"',
        },
    },
    {
        "description": "an unsupported cniVersion is refused",
        "command": "ADD",
        "stdin": conf(PREV_DEFAULT, version="0.3.1"),
        "expected": {"rc": 1, "code": 1, "nsenter": None},
    },
    {
        "description": "DEL succeeds with no output",
        "command": "DEL",
        "stdin": conf(None),
        "expected": {"rc": 0, "stdout_raw": "", "nsenter": None},
    },
    {
        "description": "VERSION lists 1.1.0",
        "command": "VERSION",
        "stdin": '{"cniVersion":"1.1.0"}',
        "expected": {"rc": 0, "versions": ["0.4.0", "1.0.0", "1.1.0"]},
    },
    {
        "description": "an unknown command is an invalid environment",
        "command": "FROB",
        "stdin": conf(None),
        "expected": {"rc": 1, "code": 4},
    },
]


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class RouteMtuPlugin(unittest.TestCase):
    def run_plugin(self, command, stdin, extra_env):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "nsenter"
            stub.write_text(STUB)
            stub.chmod(0o755)
            log = Path(tmp) / "nsenter.log"
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "STUB_LOG": str(log),
                "CNI_COMMAND": command,
                "CNI_NETNS": "/var/run/netns/test",
                "CNI_IFNAME": "eth0",
                "CNI_CONTAINERID": "test",
                **extra_env,
            }
            proc = subprocess.run(
                ["bash", str(PLUGIN)], check=False, input=stdin, capture_output=True, text=True, env=env, timeout=30
            )
            called = log.read_text().strip() if log.exists() else None
        return proc, called

    def test_cases(self):
        for case in CASES:
            with self.subTest(case["description"]):
                proc, called = self.run_plugin(case["command"], case["stdin"], case.get("env", {}))
                want = case["expected"]
                self.assertEqual(proc.returncode, want["rc"], proc.stdout + proc.stderr)
                if "nsenter" in want:
                    self.assertEqual(called, want["nsenter"])
                if "stdout" in want:
                    self.assertEqual(json.loads(proc.stdout), want["stdout"])
                if "stdout_raw" in want:
                    self.assertEqual(proc.stdout, want["stdout_raw"])
                if "code" in want:
                    self.assertEqual(json.loads(proc.stdout)["code"], want["code"])
                if "msg_contains" in want:
                    self.assertIn(want["msg_contains"], proc.stdout)
                    json.loads(proc.stdout)
                if "versions" in want:
                    self.assertEqual(json.loads(proc.stdout)["supportedVersions"], want["versions"])


if __name__ == "__main__":
    unittest.main()

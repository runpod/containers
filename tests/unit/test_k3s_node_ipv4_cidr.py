"""k3s-node.sh's is_ipv4_cidr, which checks each CIDR in K3S_NODE_SERVICE_CIDR.

The function is cut out of the script and run with sh, so the rest of the script does not run.
"""

import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "official-templates" / "k3s-node" / "k3s-node.sh"

CASES = [
    # Positive
    {"description": "k3s's default service CIDR", "value": "10.43.0.0/16", "expected": True},
    {"description": "a private /12", "value": "172.16.0.0/12", "expected": True},
    {"description": "a two-digit octet", "value": "192.168.10.0/24", "expected": True},
    # Boundary
    {"description": "all octets 0, prefix 0", "value": "0.0.0.0/0", "expected": True},
    {"description": "all octets 255, prefix 32", "value": "255.255.255.255/32", "expected": True},
    {"description": "octet 249 (2[0-4][0-9])", "value": "249.0.0.0/8", "expected": True},
    {"description": "octet 199 (1[0-9][0-9])", "value": "199.0.0.0/8", "expected": True},
    {"description": "prefix 29 ([12]?[0-9])", "value": "10.0.0.0/29", "expected": True},
    {"description": "octet 256 is out of range", "value": "10.256.0.0/16", "expected": False},
    {"description": "octet 260 is out of range", "value": "10.260.0.0/16", "expected": False},
    {"description": "octet 300 is out of range", "value": "300.0.0.0/8", "expected": False},
    {"description": "prefix 33 is out of range", "value": "10.43.0.0/33", "expected": False},
    {"description": "prefix 40 is out of range", "value": "10.43.0.0/40", "expected": False},
    # Negative
    {"description": "empty", "value": "", "expected": False},
    {"description": "no prefix", "value": "10.43.0.0", "expected": False},
    {"description": "empty prefix", "value": "10.43.0.0/", "expected": False},
    {"description": "three octets", "value": "10.43.0/16", "expected": False},
    {"description": "five octets", "value": "10.43.0.0.0/16", "expected": False},
    {"description": "empty octet", "value": "10..0.0/16", "expected": False},
    {"description": "two prefixes", "value": "10.43.0.0/16/8", "expected": False},
    {"description": "a letter", "value": "10.43.0.a/16", "expected": False},
    {"description": "an IPv6 CIDR", "value": "fd00::/108", "expected": False},
    {"description": "a negative prefix", "value": "10.43.0.0/-1", "expected": False},
    # Corner
    {"description": "a leading zero in an octet", "value": "10.043.0.0/16", "expected": False},
    {"description": "a leading zero in the prefix", "value": "10.43.0.0/016", "expected": False},
    {"description": "a leading dot", "value": ".10.43.0.0/16", "expected": False},
    {"description": "a trailing dot", "value": "10.43.0.0./16", "expected": False},
    {"description": "a newline and a second CIDR", "value": "10.43.0.0/16\n10.0.0.0/8", "expected": False},
    {"description": "a valid line then junk", "value": "10.43.0.0/16\njunk", "expected": False},
    {"description": "surrounding spaces", "value": " 10.43.0.0/16 ", "expected": False},
]


def is_ipv4_cidr_source():
    match = re.search(r"^is_ipv4_cidr\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.DOTALL | re.MULTILINE)
    if not match:
        raise AssertionError(f"is_ipv4_cidr() not found in {SCRIPT}")
    return match.group(0)


class TestIsIpv4Cidr(unittest.TestCase):
    def test_cases(self):
        func = is_ipv4_cidr_source()
        for case in CASES:
            with self.subTest(case["description"]):
                proc = subprocess.run(
                    ["sh", "-c", func + 'is_ipv4_cidr "$1"', "sh", case["value"]],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode == 0, case["expected"], proc.stderr)


if __name__ == "__main__":
    unittest.main()

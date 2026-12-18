"""Endpoints must be carried by value, never looked up by (host, port).

Every pod's SSH proxy answers at the same `ssh.runpod.io:22` and is told
apart only by the routing token in `username`. A registry keyed on address
is therefore one global slot: with two proxy-only pods in flight the second
registration wins, the first pod's checks connect to the second pod, and
they succeed — the address they reached is a live pod. Silent wrong-pod
results, not a crash.
"""

import base64
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from runpod_smoke import checks, cluster_checks
from runpod_smoke.checks import SshEndpoint, _ssh_command_prefix


PROXY_HOST = "ssh.runpod.io"


def _target(endpoint: SshEndpoint) -> str:
    """The `user@host` argv element `ssh` would connect to."""
    return _ssh_command_prefix(endpoint)[-1]


class TwoPodsOnTheSameProxy(unittest.TestCase):
    def setUp(self) -> None:
        self.pod_a = SshEndpoint(
            PROXY_HOST, 22, "pod-aaa-1111",
            "ssh pod-aaa-1111@ssh.runpod.io -i ~/.ssh/id_ed25519", pty=True,
        )
        self.pod_b = SshEndpoint(
            PROXY_HOST, 22, "pod-bbb-2222",
            "ssh pod-bbb-2222@ssh.runpod.io -i ~/.ssh/id_ed25519", pty=True,
        )

    def test_same_address_different_pod_keeps_its_own_login(self):
        self.assertEqual(self.pod_a.host, self.pod_b.host)
        self.assertEqual(self.pod_a.port, self.pod_b.port)
        self.assertEqual(_target(self.pod_a), f"pod-aaa-1111@{PROXY_HOST}")
        self.assertEqual(_target(self.pod_b), f"pod-bbb-2222@{PROXY_HOST}")

    def test_building_one_command_cannot_affect_the_other(self):
        """Interleaved, the way parallel workers actually call this."""
        before = _target(self.pod_a)
        _target(self.pod_b)
        self.assertEqual(_target(self.pod_a), before)

    def test_endpoints_are_distinct_dict_keys(self):
        """`wait_for_running` dedups its log lines per endpoint."""
        self.assertNotEqual(self.pod_a, self.pod_b)
        self.assertEqual(len({self.pod_a, self.pod_b}), 2)


class CommandConstruction(unittest.TestCase):
    def test_api_command_target_wins_over_user_at_host(self):
        """The proxy target is opaque; trust the API's own invocation."""
        endpoint = SshEndpoint(
            PROXY_HOST, 22, "ignored",
            "ssh real-token@ssh.runpod.io -i ~/.ssh/id_ed25519", pty=True,
        )
        self.assertEqual(_target(endpoint), f"real-token@{PROXY_HOST}")

    def test_pty_is_forced_with_double_t(self):
        """-t alone declines to allocate a tty when stdin is a pipe."""
        argv = _ssh_command_prefix(SshEndpoint(PROXY_HOST, 22, "tok", pty=True))
        self.assertIn("-tt", argv)

    def test_direct_endpoint_is_plain_root_with_a_port(self):
        argv = _ssh_command_prefix(SshEndpoint("38.65.239.56", 40022))
        self.assertNotIn("-tt", argv)
        self.assertEqual(argv[-1], "root@38.65.239.56")
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "40022")

    def test_port_22_is_not_passed_explicitly(self):
        self.assertNotIn("-p", _ssh_command_prefix(SshEndpoint(PROXY_HOST, 22, "t")))

    def test_falsy_when_unassigned(self):
        self.assertFalse(SshEndpoint("", 0))
        self.assertFalse(SshEndpoint("host", 0))
        self.assertTrue(SshEndpoint("host", 22))


if __name__ == "__main__":
    unittest.main()


# A stand-in for RunPod's SSH proxy: an interactive bash on a PTY that, like
# the proxy, ignores any command on its argv, echoes what is typed and ends
# the session when the shell exits. `script` differs between BSD and util-linux.
_SHELL = "bash --norc --noprofile -i"
_FAKE_PROXY = (
    ["script", "-q", "/dev/null", *_SHELL.split()] if sys.platform == "darwin"
    else ["script", "-qfec", _SHELL, "/dev/null"]
)


@unittest.skipUnless(shutil.which("bash") and shutil.which("script"),
                     "needs bash and script")
class CommandsOverAnInteractiveProxy(unittest.TestCase):
    """The proxy hands out a shell and ignores `ssh host <cmd>`: sending the
    command as an argument made every probe hang until its timeout."""

    EP = SshEndpoint(PROXY_HOST, 22, "tok", pty=True)

    def _run(self, fn, *args):
        with mock.patch.object(checks, "_ssh_command_prefix",
                               side_effect=lambda _e: list(_FAKE_PROXY)):
            return fn(self.EP, *args)

    def test_probe_succeeds(self):
        self.assertEqual(self._run(checks.ssh_probe, 15), (True, ""))

    def test_exit_status_and_output_survive_the_shell(self):
        cmd = "echo \"it's\"; cat <<EOF\nx $((2+2))\nEOF\nexit 3"
        r = self._run(checks.run_ssh, cmd, 15)
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout, "it's\nx 4\n")

    def test_simple_check_failure_is_reported(self):
        self.assertEqual(
            self._run(checks.run_simple_check, "echo FAIL: nope; false", 15),
            (False, "FAIL: nope"),
        )

    def test_cuda_check_runs_over_the_proxy(self):
        # A merge once put run_cuda_check back on `ssh host <cmd>`: every
        # proxy-only pod then "failed" CUDA with a 90s timeout.
        with mock.patch.object(checks, "cuda_check_command",
                               return_value="echo gpu ok; exit 0"):
            self.assertEqual(
                self._run(checks.run_cuda_check, "runpod/pytorch:x-cu1281"),
                (True, "gpu ok"),
            )

    def test_command_longer_than_a_terminal_line_runs(self):
        """A terminal keeps at most 4095 characters of typed-ahead input
        (1024 on macOS): the head monitoring check was cut off mid-line and
        the shell sat at its `>` prompt until the timeout."""
        cmd = f"X={'a' * 6000}; echo ${{#X}}"
        r = self._run(checks.run_ssh, cmd, 15)
        self.assertEqual((r.returncode, r.stdout), (0, "6000\n"))

    def test_undecodable_check_fails_instead_of_passing(self):
        """Without gunzip the substitution is empty and `bash -c ""` exits
        0: the check passed without having run anything."""
        bindir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bindir)
        stub = os.path.join(bindir, "gunzip")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\nexit 127\n")
        os.chmod(stub, 0o755)
        cmd = f"X={'a' * 6000}; echo ${{#X}}"
        with mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}):
            ok, out = self._run(checks.run_simple_check, cmd, 15)
        self.assertEqual((ok, out), (False, "FAIL: could not decode the check"))

    def test_timeout_keeps_what_the_check_printed(self):
        ok, out = self._run(
            checks.run_simple_check, "echo stage-1; exec sleep 30", 3,
        )
        self.assertFalse(ok)
        self.assertEqual(out, "stage-1\ncheck timed out after 3s")

    @unittest.skipIf(sys.platform == "darwin",
                     "macOS drops typed-ahead input past 1024 characters; Linux, "
                     "like the proxy, keeps a full 4095-character line")
    def test_command_too_long_for_one_line_even_gzipped_runs(self):
        """The Blender check: typed over several lines into a variable."""
        noise = base64.b64encode(os.urandom(6000)).decode()
        self.assertGreater(len(checks._pty_script(f"echo {noise}").splitlines()), 1)
        r = self._run(checks.run_ssh, f"echo {noise} | wc -c; exit 3", 20)
        self.assertEqual((r.returncode, r.stdout.strip()), (3, str(len(noise) + 1)))

    def test_typed_echo_is_not_mistaken_for_the_result(self):
        rc, out = checks._pty_result(
            'echo "__SMOKE_""BEGIN__"; bash -c "$(echo eA== | base64 -d)"; '
            'echo "__SMOKE_""RC=$?__"; exit\r\n'
            "prompt$ \r\n"
        )
        self.assertIsNone(rc)   # never ran: a dropped session, not a pass


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class DirectEndpointTimeout(unittest.TestCase):
    def test_timeout_keeps_what_the_check_printed(self):
        with mock.patch.object(checks, "_ssh_command_prefix",
                               return_value=["bash", "-c"]):
            ok, out = checks.run_simple_check(
                SshEndpoint("1.2.3.4", 40022), "echo stage-1; exec sleep 30", 3,
            )
        self.assertFalse(ok)
        self.assertEqual(out, "stage-1\ncheck timed out after 3s")

    def test_timeout_keeps_stderr_too(self):
        with mock.patch.object(checks, "_ssh_command_prefix",
                               return_value=["bash", "-c"]):
            ok, out = checks.run_simple_check(
                SshEndpoint("1.2.3.4", 40022),
                "echo stage-1; echo stuck >&2; exec sleep 30", 3,
            )
        self.assertFalse(ok)
        self.assertEqual(out, "stage-1\nstuck\ncheck timed out after 3s")


class DroppedProxySession(unittest.TestCase):
    def test_typed_chunks_are_not_reported_as_the_error(self):
        noise = base64.b64encode(os.urandom(6000)).decode()
        echo = checks._pty_script(f"echo {noise}").replace("\n", "\r\n")
        with mock.patch.object(checks, "_run_pty",
                               return_value=(255, echo + "Connection closed by remote host\r\n", "")):
            r = checks.run_ssh(SshEndpoint(PROXY_HOST, 22, "tok", pty=True), "x", 5)
        self.assertEqual((r.returncode, r.stderr), (255, "Connection closed by remote host"))


class TypedLineLength(unittest.TestCase):
    def test_short_command_is_not_gzipped(self):
        """Images without gzip keep working for every check that fits."""
        self.assertNotIn("gunzip", checks._pty_script("echo ok"))

    def test_command_too_long_for_one_line_is_typed_over_several(self):
        noise = base64.b64encode(os.urandom(6000)).decode()
        script = checks._pty_script(f"echo {noise}")
        lines = script.splitlines()
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(len(line) + 1, checks._PTY_MAX_LINE)

    def test_blender_check_can_be_typed(self):
        script = checks._pty_script(checks.blender_check_command())
        for line in script.splitlines():
            self.assertLessEqual(len(line) + 1, checks._PTY_MAX_LINE)

    def test_cluster_commands_fit_on_one_line(self):
        for cmd in (
            cluster_checks.head_monitoring_command(16, 240),
            cluster_checks.worker_monitoring_command(240),
            cluster_checks.slurm_check_command(16, 240),
        ):
            self.assertLessEqual(len(checks._pty_script(cmd)), checks._PTY_MAX_LINE)


class NonPtyEndpointsNeverTouchTheTerminal(unittest.TestCase):
    def test_stdin_is_devnull(self):
        with mock.patch.object(checks.subprocess, "run") as run:
            run.return_value = checks.subprocess.CompletedProcess([], 0, "ready\n", "")
            checks.ssh_probe(SshEndpoint("1.2.3.4", 40022))
        self.assertIs(run.call_args.kwargs["stdin"], checks.subprocess.DEVNULL)

"""The ComfyUI start.sh rules for ComfyUI's password, FileBrowser's password,
ComfyUI-Manager's security settings and user-supplied ComfyUI arguments.

Like test_jupyter_contract, each test runs the real shell function pulled out
of official-templates/comfyui/scripts/start.sh, with fakes on PATH where it
calls out, and checks what it did. ComfyUI and FileBrowser always require a
password: the variable set means it is enforced, and without it the service
does not start. Unlike Jupyter there is no *_DISABLE_AUTH opt-out. No password
ever reaches the output, which is the pod log.
"""

import argparse
import configparser
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "official-templates/comfyui/scripts/start.sh"
SECRET = "pod-secret-value-1234"
CONFIG = REPO_ROOT / "official-templates/comfyui/filebrowser/config.yaml"


def function(name: str) -> str:
    body = re.search(rf"^{name}\(\) \{{.*?^\}}", SCRIPT.read_text(), re.S | re.M)
    if not body:
        raise AssertionError(
            f"{SCRIPT}: no {name}() function found. If it was renamed, update "
            "this test; the rule it carries still has to hold."
        )
    return body.group(0)


def constants(*names: str) -> str:
    """The script's top-level NAME=value lines, for functions that read them."""
    lines = []
    for name in names:
        line = re.search(rf"^{name}=.*$", SCRIPT.read_text(), re.M)
        if not line:
            raise AssertionError(f"{SCRIPT}: no {name}= assignment found.")
        lines.append(line.group(0))
    return "\n".join(lines) + "\n"


class Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.bin = self.work / "bin"
        self.bin.mkdir()

    def run_bash(self, script: str, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", script],
            env={"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.work), **env},
            cwd=self.work, capture_output=True, text=True, timeout=60,
        )


class ComfyUIAuthMode(Sandbox):
    def mode(self, env: dict) -> tuple[str, str]:
        result = self.run_bash(
            constants("PASSWORD_DEFAULT_MIN_LENGTH", "PASSWORD_RECOMMENDED_MIN_LENGTH")
            + function("password_unavailable") + "\n" + function("warn_if_password_short")
            + "\n" + function("resolve_comfyui_auth")
            + '\nresolve_comfyui_auth\necho "MODE=$COMFYUI_AUTH_MODE"'
            + '\necho "REASON=$COMFYUI_OFF_REASON"', env)
        mode = re.search(r"^MODE=(\w*)$", result.stdout, re.M).group(1)
        return mode, result.stdout + result.stderr

    def test_nonblank_password_starts_comfyui(self) -> None:
        for password in ("x" * 12, "x" * 13, " padded value "):
            with self.subTest(password=password):
                self.assertEqual(self.mode({"COMFYUI_PASSWORD": password})[0], "proxy")

    def test_configured_minimum_controls_startup(self) -> None:
        for minimum in (1, 8, 16):
            env = {"RUNPOD_MIN_LENGTH_COMFYUI_PASSWORD": str(minimum)}
            self.assertEqual(self.mode({**env, "COMFYUI_PASSWORD": "x" * minimum})[0], "proxy")
            self.assertEqual(self.mode({**env, "COMFYUI_PASSWORD": "x" * (minimum - 1)})[0], "off")
        self.assertEqual(self.mode({"COMFYUI_PASSWORD": "x" * 11})[0], "off")

    def test_minimum_from_template_environment(self) -> None:
        for setting, minimum in (("", 12), ("0", 12), (" \t", 12), (" 8\n", 8)):
            with self.subTest(setting=setting):
                env = {"RUNPOD_MIN_LENGTH_COMFYUI_PASSWORD": setting}
                self.assertEqual(self.mode({**env, "COMFYUI_PASSWORD": "x" * minimum})[0], "proxy")
                mode, out = self.mode({**env, "COMFYUI_PASSWORD": "x" * (minimum - 1)})
                self.assertEqual(mode, "off")
                self.assertIn(f"must contain at least {minimum} characters", out)
        mode, out = self.mode({"COMFYUI_PASSWORD": "longenoughpassword",
                               "RUNPOD_MIN_LENGTH_COMFYUI_PASSWORD": "1 2"})
        self.assertEqual(mode, "off")
        self.assertIn("invalid minimum length", out)

    def test_blank_password_reports_blank(self) -> None:
        for password in (" ", " \t"):
            with self.subTest(password=password):
                mode, out = self.mode({"COMFYUI_PASSWORD": password})
                self.assertEqual(mode, "off")
                self.assertIn("REASON=is blank (whitespace only)", out)

    def test_short_password_warns_without_blocking_or_logging_it(self) -> None:
        mode, out = self.mode({"COMFYUI_PASSWORD": "tiny-secret", "RUNPOD_MIN_LENGTH_COMFYUI_PASSWORD": "8"})
        self.assertEqual(mode, "proxy")
        self.assertIn("COMFYUI_PASSWORD accepted. We recommend a password of at least 12 characters", out)
        self.assertNotIn("tiny-secret", out)

    def test_recommended_length_does_not_warn(self) -> None:
        _, out = self.mode({"COMFYUI_PASSWORD": SECRET})
        self.assertNotIn("We recommend a password", out)

    def test_password_puts_the_proxy_in_front(self) -> None:
        mode, out = self.mode({"COMFYUI_PASSWORD": SECRET})
        self.assertEqual(mode, "proxy")
        self.assertNotIn(SECRET, out)

    def test_neither_variable_does_not_start_comfyui(self) -> None:
        for env in ({}, {"COMFYUI_PASSWORD": ""}):
            with self.subTest(env=env):
                mode, out = self.mode(env)
                self.assertEqual(mode, "off")
                self.assertIn("REASON=is not set", out)

    def test_there_is_no_opt_out(self) -> None:
        """COMFYUI_DISABLE_AUTH, which an earlier rc honoured, changes nothing."""
        mode, out = self.mode({"COMFYUI_DISABLE_AUTH": "true"})
        self.assertEqual(mode, "off")
        self.assertNotIn("NO authentication", out)
        mode, out = self.mode({"COMFYUI_DISABLE_AUTH": "true", "COMFYUI_PASSWORD": SECRET})
        self.assertEqual(mode, "proxy")
        self.assertNotIn(SECRET, out)


class MainProgram(unittest.TestCase):
    """The parts of the main program that are not functions, read as text."""

    text = SCRIPT.read_text()

    def test_off_holds_the_pod_before_comfyui_setup(self) -> None:
        gate = re.search(
            r'^if \[ "\$COMFYUI_AUTH_MODE" = off \]; then\n(.*?)^fi$',
            self.text, re.S | re.M)
        self.assertIsNotNone(gate, "the COMFYUI_AUTH_MODE=off gate is gone")
        self.assertIn("COMFYUI_PASSWORD $COMFYUI_OFF_REASON", gate.group(1))
        self.assertIn("start_password_notice ComfyUI", gate.group(1))
        self.assertLess(gate.group(1).index("start_password_notice"), gate.group(1).index("hold_pod"))
        self.assertIn("hold_pod", gate.group(1))
        self.assertIn("exit 0", gate.group(1))
        self.assertLess(gate.start(), self.text.index("\nupgrade_comfyui_if_needed\n"))
        self.assertLess(gate.start(), self.text.index("python main.py"))
        self.assertGreater(gate.start(), self.text.index("trap on_shutdown SIGTERM SIGINT"),
                           "a stop during the hold must still run on_shutdown")

    def test_shutdown_stops_the_restart_loop_then_the_proxy(self) -> None:
        shutdown = function("on_shutdown")
        loop = shutdown.index('kill "$PROXY_PID"')
        self.assertLess(loop, shutdown.index('pkill -TERM -f "$AUTH_PROXY"'))

    def test_no_opt_out_variables(self) -> None:
        """ComfyUI and FileBrowser always need a password; only Jupyter keeps
        its JUPYTER_DISABLE_AUTH."""
        for name in ("COMFYUI_DISABLE_AUTH", "FILEBROWSER_DISABLE_AUTH", "noauth\n"):
            self.assertNotIn(name, self.text.replace("switched to noauth.", ""))
        code = "\n".join(line for line in self.text.splitlines()
                         if not line.lstrip().startswith("#"))
        self.assertNotIn("--listen 0.0.0.0", code)

    def test_no_permissive_cors(self) -> None:
        launch = self.text[self.text.index("COMFY_ARGS=("):]
        self.assertNotIn("--enable-cors-header", launch.split("python main.py")[0]
                         .replace("# No --enable-cors-header", ""))

    def test_passwords_are_never_echoed(self) -> None:
        for line in self.text.splitlines():
            if re.search(r"\b(echo|printf)\b", line):
                with self.subTest(line=line.strip()):
                    self.assertNotRegex(
                        line, r"\$\{?(COMFYUI|FILEBROWSER)_PASSWORD(?!\w)")


class UserArgs(Sandbox):
    def args(self, content: str) -> tuple[list, str]:
        args_file = self.work / "comfyui_args.txt"
        args_file.write_text(content)
        result = self.run_bash(
            function("append_user_args")
            + "\nCOMFY_ARGS=(--listen 127.0.0.1 --port 18188)"
            + "\nappend_user_args\nprintf 'ARG:%s\\n' \"${COMFY_ARGS[@]}\"",
            {"ARGS_FILE": str(args_file)})
        args = re.findall(r"^ARG:(.*)$", result.stdout, re.M)
        return args, result.stdout

    def test_listen_and_port_cannot_be_overridden(self) -> None:
        cases = {
            "--listen 0.0.0.0\n--preview-method auto\n": ["--preview-method", "auto"],
            "--listen\n--lowvram\n": ["--lowvram"],
            "--listen --port 9000 --lowvram": ["--lowvram"],
            "--listen=0.0.0.0 --port=8188\n--lowvram": ["--lowvram"],
            "# --listen 0.0.0.0\n--max-batch-size 8": ["--max-batch-size", "8"],
            "--port 8188 --listen 0.0.0.0,::": [],
        }
        for content, extra in cases.items():
            with self.subTest(content=content):
                args, out = self.args(content)
                self.assertEqual(args, ["--listen", "127.0.0.1", "--port", "18188", *extra])
                if "--listen" in content.replace("# --listen", ""):
                    self.assertIn("WARNING: ignoring --listen", out)

    def test_other_arguments_pass_through(self) -> None:
        args, _ = self.args("--max-batch-size 8\n--preview-method auto\n")
        self.assertEqual(args[4:], ["--max-batch-size", "8", "--preview-method", "auto"])

    def test_double_dash_is_dropped(self) -> None:
        args, out = self.args("--lowvram\n--\n")
        self.assertEqual(args[4:], ["--lowvram"])
        self.assertIn("WARNING: ignoring --", out)


class ComfyArgs(Sandbox):
    """build_comfy_args: what ComfyUI ends up listening on, as its own
    argparse would read the final command line."""

    def build(self, mode: str, content: str) -> tuple[list, str]:
        args_file = self.work / "comfyui_args.txt"
        args_file.write_text(content)
        result = self.run_bash(
            constants("COMFYUI_PUBLIC_PORT", "COMFYUI_INTERNAL_PORT")
            + function("append_user_args") + "\n" + function("build_comfy_args")
            + "\nbuild_comfy_args\nprintf 'ARG:%s\\n' \"${COMFY_ARGS[@]}\""
            + '\necho "PORT=$COMFY_LISTEN_PORT"',
            {"ARGS_FILE": str(args_file), "COMFYUI_AUTH_MODE": mode})
        args = re.findall(r"^ARG:(.*)$", result.stdout, re.M)
        port = re.search(r"^PORT=(\d+)$", result.stdout, re.M).group(1)
        return args, port

    @staticmethod
    def parse(args: list):
        """The --listen/--port definitions from ComfyUI's comfy/cli_args.py,
        with argparse's defaults (prefix matching on, last value wins)."""
        parser = argparse.ArgumentParser()
        parser.add_argument("--listen", type=str, default="127.0.0.1",
                            nargs="?", const="0.0.0.0,::")
        parser.add_argument("--port", type=int, default=8188)
        parser.add_argument("--lowvram", action="store_true")
        parser.add_argument("--log-stdout", action="store_true")
        parser.add_argument("--enable-manager", action="store_true")
        parser.add_argument("--enable-manager-legacy-ui", action="store_true")
        return parser.parse_args(args)

    def test_comfyui_is_loopback_only_behind_the_proxy(self) -> None:
        args, port = self.build("proxy", "")
        self.assertEqual(port, "18188")
        parsed = self.parse(args)
        self.assertEqual((parsed.listen, parsed.port), ("127.0.0.1", 18188))

    def test_no_mode_puts_comfyui_on_the_network(self) -> None:
        """There is no opt-out: whatever the mode says, ComfyUI is loopback-only."""
        for mode in ("proxy", "disabled", ""):
            with self.subTest(mode=mode):
                args, port = self.build(mode, "")
                self.assertEqual(port, "18188")
                parsed = self.parse(args)
                self.assertEqual((parsed.listen, parsed.port), ("127.0.0.1", 18188))

    def test_abbreviated_flags_cannot_open_comfyui(self) -> None:
        """argparse takes `--lis` for --listen; the script's own flags come
        last, so they win whatever the args file says."""
        for content in ("--lis 0.0.0.0 --po 8188", "--liste\n--lowvram",
                        "--listen 0.0.0.0", "--lis=0.0.0.0 --por=1"):
            with self.subTest(content=content):
                args, _ = self.build("proxy", content)
                parsed = self.parse(args)
                self.assertEqual((parsed.listen, parsed.port), ("127.0.0.1", 18188))


class AuthProxyRestart(Sandbox):
    def test_proxy_is_restarted_until_it_refuses_its_config(self) -> None:
        runs = self.work / "runs"
        fake = self.bin / "fake-python"
        # Exits 1 (a crash) twice, then 2 (bad config).
        fake.write_text(
            "#!/bin/bash\n"
            f'echo "$COMFYUI_PROXY_PORT $COMFYUI_UPSTREAM" >> {runs}\n'
            f'[ "$(wc -l < {runs})" -ge 3 ] && exit 2\n'
            "exit 1\n")
        fake.chmod(0o755)
        result = self.run_bash(
            constants("COMFYUI_PUBLIC_PORT", "COMFYUI_INTERNAL_PORT")
            + function("run_auth_proxy") + "\nrun_auth_proxy",
            {"SYSTEM_PYTHON": str(fake), "AUTH_PROXY": "proxy.py",
             "AUTH_PROXY_RESTART_DELAY": "0", "COMFYUI_PASSWORD": SECRET})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(runs.read_text().splitlines(),
                         ["8188 127.0.0.1:18188"] * 3)
        self.assertEqual(result.stdout.count("restarting it"), 2)
        self.assertIn("refused to start", result.stdout)
        self.assertNotIn(SECRET, result.stdout + result.stderr)

    def run_loop(self, script: str, overrides: str = "") -> tuple[subprocess.CompletedProcess, list[str]]:
        runs = self.work / "runs"
        fake = self.bin / "fake-python"
        fake.write_text(f"#!/bin/bash\necho run >> {runs}\nn=$(wc -l < {runs})\n{script}")
        fake.chmod(0o755)
        result = self.run_bash(
            constants("COMFYUI_PUBLIC_PORT", "COMFYUI_INTERNAL_PORT",
                      "AUTH_PROXY_MAX_FAST_FAILURES",
                      "AUTH_PROXY_FAST_FAILURE_SECONDS")
            + overrides
            + function("run_auth_proxy") + "\nrun_auth_proxy",
            {"SYSTEM_PYTHON": str(fake), "AUTH_PROXY": "proxy.py",
             "AUTH_PROXY_RESTART_DELAY": "0", "COMFYUI_PASSWORD": SECRET})
        return result, runs.read_text().splitlines()

    def test_gives_up_after_repeated_fast_failures(self) -> None:
        """A cause the proxy cannot report as 2 (port in use) must not loop
        forever, logging a warning every few seconds."""
        result, runs = self.run_loop("exit 1\n")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(runs), 5)
        self.assertEqual(result.stdout.count("restarting it"), 4)
        self.assertIn("giving up", result.stdout)

    def test_a_long_run_resets_the_count(self) -> None:
        """Runs that lived past the fast-failure window are crashes worth
        restarting; only consecutive fast exits count towards giving up."""
        # Runs 1-4 die at once, run 5 outlives a 1s window, runs 6-9 die at
        # once, run 10 refuses its config. Without the reset, 8 fast exits
        # would have given up at run 5.
        result, runs = self.run_loop(
            '[ "$n" -eq 5 ] && sleep 2.2\n[ "$n" -ge 10 ] && exit 2\nexit 1\n',
            overrides="AUTH_PROXY_FAST_FAILURE_SECONDS=1\n")
        self.assertEqual(len(runs), 10)
        self.assertIn("refused to start", result.stdout)
        self.assertNotIn("giving up", result.stdout)


class ManagerSecurity(Sandbox):
    def pin(self) -> subprocess.CompletedProcess:
        return self.run_bash(
            function("pin_manager_security") + "\npin_manager_security",
            {"SYSTEM_PYTHON": sys.executable, "COMFYUI_DIR": str(self.work / "ComfyUI")})

    def read(self, path: Path) -> configparser.SectionProxy:
        config = configparser.ConfigParser(interpolation=None)
        config.read(path)
        return config["default"]

    def assert_pinned(self, path: Path) -> None:
        section = self.read(path)
        self.assertEqual(section["security_level"], "normal")
        self.assertEqual(section["allow_git_url_install"], "False")
        self.assertEqual(section["allow_pip_install"], "False")

    def test_fresh_volume_gets_a_pinned_config(self) -> None:
        self.pin()
        self.assert_pinned(self.work / "ComfyUI/user/__manager/config.ini")

    def test_weakened_config_is_pinned_and_the_rest_kept(self) -> None:
        path = self.work / "ComfyUI/user/__manager/config.ini"
        path.parent.mkdir(parents=True)
        path.write_text(
            "[default]\nsecurity_level = weak\nallow_git_url_install = True\n"
            "allow_pip_install = true\nchannel_url = https://example.invalid/%x\n"
            "preview_method = auto\n")
        self.pin()
        self.assert_pinned(path)
        self.assertEqual(self.read(path)["preview_method"], "auto")
        self.assertEqual(self.read(path)["channel_url"], "https://example.invalid/%x")

    def test_legacy_config_awaiting_migration_is_pinned_in_place(self) -> None:
        """Manager moves a legacy config into __manager only while the new one
        is absent, so the legacy file is pinned and the new one not created."""
        legacy = self.work / "ComfyUI/user/default/ComfyUI-Manager/config.ini"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("[default]\nsecurity_level = normal-\n")
        self.pin()
        self.assert_pinned(legacy)
        self.assertFalse((self.work / "ComfyUI/user/__manager/config.ini").exists())


# Records the config FileBrowser was started with and whether it got the
# admin password, never the password itself.
FAKE_FILEBROWSER = """#!/bin/bash
{
  echo "ARGS=$*"
  echo "CONFIG=$FILEBROWSER_CONFIG"
  [ "$FILEBROWSER_ADMIN_PASSWORD" = "$EXPECT_PASSWORD" ] && echo "ADMIN_PASSWORD=match"
} >> "$RECORD"
cp "$FILEBROWSER_CONFIG" "$RECORD.config"
"""


class ImageManagerWins(Sandbox):
    """comfyui_manager is patched in the image. The venv is created with
    --system-site-packages, so a copy installed into it comes first on sys.path
    and would run a Manager with none of the Runpod fixes. Nothing on the
    startup path may put one there, whatever the workspace ComfyUI pins."""

    def fake_python(self, freeze: str, probe_exit: int, version: str = "4.2.2") -> Path:
        log = self.work / "python.log"
        (self.bin / "python").write_text(f"""#!/bin/bash
printf '%s\\n' "$*" >> {log}
case "$*" in
    "-m pip freeze")        printf '%b' {freeze!r} ;;
    "-m pip install"*)      ;;
    "-m pip uninstall"*)    ;;
    "-c "*)                 echo {version} ;;
    "-")                    cat > /dev/null; exit {probe_exit} ;;
esac
exit 0
""")
        (self.bin / "python").chmod(0o755)
        return log

    def comfyui_dir(self, requirements: str, manager_pin: str) -> Path:
        comfyui = self.work / "ComfyUI"
        comfyui.mkdir(exist_ok=True)
        (comfyui / "requirements.txt").write_text(requirements)
        (comfyui / "manager_requirements.txt").write_text(manager_pin)
        return comfyui

    def sync(self, requirements: str, manager_pin: str, freeze: str):
        log = self.fake_python(freeze, probe_exit=1)
        comfyui = self.comfyui_dir(requirements, manager_pin)
        result = self.run_bash(
            "run_with_heartbeat() { shift; \"$@\"; }\n"
            + function("sync_comfyui_pinned_packages")
            + "\nsync_comfyui_pinned_packages",
            {"COMFYUI_DIR": str(comfyui), "VENV_DIR": str(self.work / "venv")})
        return log.read_text() if log.exists() else "", result.stdout + result.stderr

    def test_a_manager_pin_is_never_installed_into_the_venv(self) -> None:
        """The workspace moved ahead and asks for a newer Manager. Other pins
        are still installed; the Manager pin is not."""
        calls, out = self.sync(
            requirements="comfy-kitchen==2.0.0\n",
            manager_pin="comfyui_manager==4.3.0\n",
            freeze="comfy-kitchen==1.0.0\ncomfyui-manager==4.2.2\n")
        self.assertIn("comfy-kitchen==2.0.0", calls)
        self.assertNotIn("comfyui_manager", calls)
        self.assertNotIn("comfyui-manager", calls)
        self.assertNotIn("4.3.0", calls)

    def test_a_matching_manager_pin_is_not_installed_either(self) -> None:
        calls, _ = self.sync(
            requirements="comfy-kitchen==1.0.0\n",
            manager_pin="comfyui_manager==4.2.2\n",
            freeze="comfy-kitchen==1.0.0\n")
        self.assertNotIn("pip install", calls)

    def test_a_venv_copy_is_removed(self) -> None:
        log = self.fake_python("", probe_exit=0)
        comfyui = self.comfyui_dir("", "comfyui_manager==4.2.2\n")
        self.run_bash(
            function("pin_image_manager") + "\npin_image_manager",
            {"COMFYUI_DIR": str(comfyui), "VENV_DIR": str(self.work / "venv")})
        self.assertIn("-m pip uninstall -y comfyui_manager", log.read_text())

    def test_no_venv_copy_means_no_uninstall(self) -> None:
        log = self.fake_python("", probe_exit=1)
        comfyui = self.comfyui_dir("", "comfyui_manager==4.2.2\n")
        self.run_bash(
            function("pin_image_manager") + "\npin_image_manager",
            {"COMFYUI_DIR": str(comfyui), "VENV_DIR": str(self.work / "venv")})
        self.assertNotIn("uninstall", log.read_text())

    def test_a_differing_pin_is_reported_not_installed(self) -> None:
        log = self.fake_python("", probe_exit=1, version="4.2.2")
        comfyui = self.comfyui_dir("", "comfyui_manager==4.3.0\n")
        result = self.run_bash(
            function("pin_image_manager") + "\npin_image_manager",
            {"COMFYUI_DIR": str(comfyui), "VENV_DIR": str(self.work / "venv")})
        out = result.stdout + result.stderr
        self.assertIn("asks for ComfyUI-Manager 4.3.0", out)
        self.assertIn("this image ships 4.2.2", out)
        self.assertNotIn("pip install", log.read_text())


class FileBrowser(Sandbox):
    """start_filebrowser against a copy of the shipped config, with the
    volume paths moved into the sandbox."""

    def start(self, env: dict, quantum_db: bool = False, classic_db: str | None = None,
              config: str | None = None) -> tuple[dict, str]:
        fake_bin = self.bin / "filebrowser"
        fake_bin.write_text(FAKE_FILEBROWSER)
        fake_bin.chmod(0o755)
        base = self.work / f"run{len(list(self.work.glob('run*')))}"
        slim = base / "runpod-slim"
        slim.mkdir(parents=True)
        record = base / "record"
        db, classic = slim / "filebrowser.sqlite", slim / "filebrowser.db"
        if quantum_db:
            db.write_text("sqlite")
        if classic_db is not None:
            classic.write_text(classic_db)
        baked = base / "config.yaml"
        baked.write_text((config if config is not None else CONFIG.read_text())
                         .replace("/workspace/runpod-slim", str(slim)))
        funcs = ('start_password_notice() { echo "NOTICE=$1 MIN=$2"; }\n' + function("filebrowser_not_started") + "\n" + function("start_filebrowser")
                 ).replace("/filebrowser.log", str(base / "filebrowser.log")
                 ).replace("/tmp/filebrowser-migrate.yaml", str(base / "migrate.yaml"))
        script = (function("password_unavailable") + "\n" + function("warn_if_password_short")
                  + "\n" + constants("FILEBROWSER_DB", "CLASSIC_FILEBROWSER_DB",
                                     "PASSWORD_DEFAULT_MIN_LENGTH", "PASSWORD_RECOMMENDED_MIN_LENGTH").replace("/workspace/runpod-slim", str(slim))
                  + funcs + "\nset -e\nstart_filebrowser\nwait")
        result = self.run_bash(script, {
            "RECORD": str(record), "FILEBROWSER_CONFIG": str(baked),
            "EXPECT_PASSWORD": env.get("FILEBROWSER_PASSWORD", "-"), **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        run = {}
        if record.exists():
            for line in record.read_text().splitlines():
                key, _, value = line.partition("=")
                run[key] = value
            run["config_text"] = Path(f"{record}.config").read_text()
        run["baked"], run["classic"] = baked, classic
        return run, result.stdout + result.stderr

    def assert_not_started(self, run: dict, out: str, reason: str) -> None:
        self.assertIn("NOTICE=FileBrowser", out)
        self.assertNotIn("CONFIG", run, "FileBrowser must not run")
        self.assertIn(f"FILEBROWSER_PASSWORD {reason}, so FileBrowser was not started.", out)
        # Boxed like the ComfyUI banner, so it is not lost above ComfyUI's
        # startup output.
        box = out.split("=============================================")
        self.assertEqual(len(box), 3, out)
        self.assertIn("FileBrowser was not started", box[1])

    def test_no_password_does_not_start_filebrowser(self) -> None:
        run, out = self.start({}, quantum_db=True)
        self.assert_not_started(run, out, "is not set")
        run, out = self.start({"FILEBROWSER_PASSWORD": ""})
        self.assert_not_started(run, out, "is not set")

    def test_nonblank_password_starts_filebrowser(self) -> None:
        for password in ("x" * 12, "x" * 13, " padded value "):
            with self.subTest(password=password):
                run, _ = self.start({"FILEBROWSER_PASSWORD": password})
                self.assertEqual(run.get("ADMIN_PASSWORD"), "match")
                self.assertRegex(run["config_text"], r"(?m)^      minLength: 12$")

    def test_filebrowser_temp_directory_failure_returns_success(self) -> None:
        mktemp = self.bin / "mktemp"
        mktemp.write_text("#!/bin/sh\nexit 1\n")
        mktemp.chmod(0o755)
        run, out = self.start({"FILEBROWSER_PASSWORD": "abcdefgh",
                               "RUNPOD_MIN_LENGTH_FILEBROWSER_PASSWORD": "8"})
        self.assertNotIn("CONFIG", run)
        self.assertIn("could not create a temporary FileBrowser config directory", out)

    def test_filebrowser_passes_its_configured_minimum_to_the_page(self) -> None:
        run, out = self.start({"FILEBROWSER_PASSWORD": "x" * 11})
        self.assert_not_started(run, out, "must contain at least 12 characters")
        self.assertIn("NOTICE=FileBrowser MIN=12", out)
        run, out = self.start({"FILEBROWSER_PASSWORD": "short", "RUNPOD_MIN_LENGTH_FILEBROWSER_PASSWORD": "9"})
        self.assert_not_started(run, out, "must contain at least 9 characters")
        self.assertIn("NOTICE=FileBrowser MIN=9", out)
        run, _ = self.start({"FILEBROWSER_PASSWORD": "a", "RUNPOD_MIN_LENGTH_FILEBROWSER_PASSWORD": "1"})
        self.assertEqual(run.get("ADMIN_PASSWORD"), "match")
        self.assertRegex(run["config_text"], r"(?m)^      minLength: 1$")

    def test_blank_password_reports_blank(self) -> None:
        for password in (" ", " \t"):
            with self.subTest(password=password):
                run, out = self.start({"FILEBROWSER_PASSWORD": password})
                self.assert_not_started(run, out, "is blank (whitespace only)")

    def test_short_password_warns_without_blocking_or_logging_it(self) -> None:
        run, out = self.start({"FILEBROWSER_PASSWORD": "tiny-secret", "RUNPOD_MIN_LENGTH_FILEBROWSER_PASSWORD": "8"})
        self.assertEqual(run.get("ADMIN_PASSWORD"), "match")
        self.assertIn("FILEBROWSER_PASSWORD accepted. We recommend a password of at least 12 characters", out)
        self.assertNotIn("tiny-secret", out)

    def test_recommended_length_does_not_warn(self) -> None:
        _, out = self.start({"FILEBROWSER_PASSWORD": SECRET})
        self.assertNotIn("We recommend a password", out)

    def test_no_default_password_anywhere(self) -> None:
        for text in (function("start_filebrowser"), CONFIG.read_text()):
            self.assertNotIn("adminadmin12", text)
            self.assertNotIn("adminPassword", text)

    def test_password_on_a_new_volume(self) -> None:
        run, out = self.start({"FILEBROWSER_PASSWORD": SECRET})
        self.assertEqual(run["CONFIG"], str(run["baked"]))
        self.assertEqual(run.get("ADMIN_PASSWORD"), "match")
        self.assertNotIn("migrateFrom:", run["config_text"])
        self.assertNotIn(SECRET, out)

    def test_existing_quantum_database_is_not_migrated_again(self) -> None:
        """migrateFrom must not stay in the config: FileBrowser refuses to
        start once the classic file it names is deleted."""
        run, _ = self.start({"FILEBROWSER_PASSWORD": SECRET}, quantum_db=True, classic_db="bolt")
        self.assertEqual(run["CONFIG"], str(run["baked"]))
        self.assertNotIn("migrateFrom:", run["config_text"])

    def test_classic_database_is_migrated_and_kept(self) -> None:
        run, out = self.start({"FILEBROWSER_PASSWORD": SECRET}, classic_db="bolt")
        self.assertNotEqual(run["CONFIG"], str(run["baked"]))
        self.assertEqual(run.get("ADMIN_PASSWORD"), "match")
        baked = run["baked"].read_text().splitlines()
        migrate = run["config_text"].splitlines()
        added = [line for line in migrate if line not in baked]
        self.assertEqual(added, [f'    migrateFrom: "{run["classic"]}"'])
        self.assertEqual(migrate.index(added[0]) - 1,
                         migrate.index(f'    path: "{run["classic"].parent / "filebrowser.sqlite"}"'))
        self.assertEqual(run["classic"].read_text(), "bolt")
        self.assertIn("you can delete it", out)
        self.assertNotIn(SECRET, out)

    def test_empty_classic_database_is_not_migrated(self) -> None:
        run, _ = self.start({"FILEBROWSER_PASSWORD": SECRET}, classic_db="")
        self.assertEqual(run["CONFIG"], str(run["baked"]))

    def test_unmatched_config_does_not_start(self) -> None:
        """If the database path in config.yaml and start.sh drift apart, the
        migration cannot be wired in; say so instead of starting on an empty
        database."""
        config = CONFIG.read_text().replace("filebrowser.sqlite", "other.sqlite")
        run, out = self.start({"FILEBROWSER_PASSWORD": SECRET}, classic_db="bolt", config=config)
        self.assertNotIn("CONFIG", run)
        self.assertIn("FileBrowser was not started", out)

    def test_there_is_no_opt_out(self) -> None:
        """FILEBROWSER_DISABLE_AUTH, which an earlier rc honoured, changes
        nothing: without a password FileBrowser stays off."""
        run, out = self.start({"FILEBROWSER_DISABLE_AUTH": "true"}, quantum_db=True)
        self.assert_not_started(run, out, "is not set")


class FileBrowserConfig(unittest.TestCase):
    """Keys of the shipped config that make FileBrowser fail or misbehave
    when wrong. Read as text: the unit job has no YAML parser."""

    text = CONFIG.read_text()

    def key(self, *path: str) -> str:
        indent, block = 0, self.text
        for name in path:
            match = re.search(rf"^{' ' * indent}{name}:(.*)$", block, re.M)
            self.assertIsNotNone(match, f"{'.'.join(path)} missing from {CONFIG}")
            block = block[match.end():]
            indent += 2
        return match.group(1).split("#")[0].strip().strip('"')

    def test_listen_port_is_http_port_8080(self) -> None:
        self.assertEqual(self.key("http", "port"), "8080")
        self.assertNotRegex(self.text, r"(?m)^  port:.*\n(?:.*\n)*?^http:")

    def test_trusts_the_runpod_proxy(self) -> None:
        self.assertEqual(self.key("http", "trustProxyHeaders"), "true")

    def test_serves_workspace_with_password_login(self) -> None:
        self.assertIn('    - path: "/workspace"', self.text)
        self.assertEqual(self.key("auth", "adminUsername"), "admin")
        self.assertEqual(self.key("auth", "methods", "password", "enabled"), "true")
        self.assertNotIn("noauth", self.text)

    def test_database_path(self) -> None:
        path = self.key("server", "database", "path")
        self.assertNotEqual(Path(path).name, "database.db")
        self.assertEqual(f'FILEBROWSER_DB="{path}"',
                         constants("FILEBROWSER_DB").strip())
        self.assertNotIn("migrateFrom:", self.text)


if __name__ == "__main__":
    unittest.main()

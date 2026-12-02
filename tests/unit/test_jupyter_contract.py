"""Every template's start.sh must treat the JupyterLab token and allowed
origins the same way.

Two independent scripts launch Jupyter: container-template/start.sh (copied
into official-templates/base, so pytorch, rocm, autoresearch and
pytorch-cluster inherit it) and official-templates/comfyui's own copy. They
have already drifted once in each direction -- ComfyUI served an
unauthenticated JupyterLab when JUPYTER_PASSWORD was unset, then replaced that
with a token generated per boot that the console can never read.

Each test below states one rule and asserts it against every script, by
running the real start_jupyter with a fake `jupyter` on PATH and inspecting
the arguments it was invoked with. Adding a template means adding its
start.sh to SCRIPTS; the rules then apply to it too.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

SCRIPTS = [
    "container-template/start.sh",
    "official-templates/comfyui/scripts/start.sh",
]

# Absolute paths the scripts write to as root. Rewritten into the sandbox so
# the test runs as an ordinary user; nothing else about the function changes.
SANDBOXED_PATHS = ["/jupyter.log", "/workspace"]

NOT_STARTED = object()

# A fake `jupyter` and a fake `python -m jupyter` — the two scripts invoke it
# differently — recording argv and exiting at once, so the `wait` below is
# immediate. One script then reports "FAILED to start" because the child is
# already gone; that is irrelevant here, the recorded argv is what matters.
STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "$RECORD"
"""


# start_jupyter and the helpers it calls. A helper left out is "command not
# found" in `bash -c`, which has no set -e, so its rule would silently pass.
FUNCTIONS = ["jupyter_origin_args", "start_jupyter"]


def extract_functions(script: Path) -> str:
    text = script.read_text()
    bodies = []
    for name in FUNCTIONS:
        body = re.search(rf"^{name}\(\) \{{.*?^\}}", text, re.S | re.M)
        if not body:
            raise AssertionError(
                f"{script}: no {name}() function found. If it was renamed, "
                "update this test — the Jupyter rules still have to hold."
            )
        bodies.append(body.group(0))
    return "\n".join(bodies)


def run_start_jupyter(script_rel: str, env: dict, sandbox: Path) -> object:
    """Run the real start_jupyter under `env`; return its argv, or NOT_STARTED."""
    work = Path(tempfile.mkdtemp(dir=sandbox))
    record = work / "argv"
    bindir = work / "bin"
    bindir.mkdir()
    for name in ("jupyter", "python"):
        stub = bindir / name
        stub.write_text(STUB)
        stub.chmod(0o755)
    # The scripts check JUPYTER_ALLOW_ORIGIN_PAT with a real interpreter,
    # python3 or python3.12 depending on the image.
    (bindir / "python3.12").symlink_to(shutil.which("python3"))

    func = extract_functions(REPO_ROOT / script_rel)
    for path in SANDBOXED_PATHS:
        func = func.replace(path, str(work) + path)

    child_env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "RECORD": str(record),
        "HOME": str(work),
        **env,
    }
    subprocess.run(
        # Jupyter is backgrounded; `wait` makes the recording deterministic
        # instead of racing the parent shell's exit.
        ["bash", "-c", f"{func}\nstart_jupyter\nwait"],
        env=child_env,
        cwd=work,
        capture_output=True,
        text=True,
        timeout=60,
    )

    if not record.exists() or not record.read_text().strip():
        return NOT_STARTED
    return record.read_text()


class StartJupyterCase(unittest.TestCase):
    """Runs start_jupyter from each script in a shared sandbox."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.sandbox = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def argv_for(self, script: str, env: dict) -> str:
        argv = run_start_jupyter(script, env, self.sandbox)
        self.assertIsNot(argv, NOT_STARTED, f"{script}: jupyter did not start")
        return argv

    def token_for(self, script: str, env: dict) -> object:
        argv = run_start_jupyter(script, env, self.sandbox)
        if argv is NOT_STARTED:
            return argv
        token = re.search(r"--IdentityProvider\.token=(\S*)", argv)
        if not token:
            raise AssertionError(
                f"{script}: jupyter was started without an "
                f"--IdentityProvider.token argument at all: {argv!r}"
            )
        return token.group(1)

    def origin_pat_for(self, script: str, env: dict) -> object:
        """The allow_origin_pat value, or None. Fails on allow_origin=."""
        argv = self.argv_for(script, {"JUPYTER_PASSWORD": "x", **env})
        self.assertNotIn("--ServerApp.allow_origin=", argv)
        pat = re.search(r"--ServerApp\.allow_origin_pat=(\S*)", argv)
        return pat.group(1) if pat else None


class JupyterTokenContract(StartJupyterCase):
    """The same rules, asserted against every template start script."""

    def test_no_password_does_not_start_jupyter(self) -> None:
        """Rule 1. The regression TEM-89 introduced: with nothing set, the
        container must not invent a token — a container-side token never
        reaches the pod env, so the console cannot use it and it changes
        every boot."""
        for script in SCRIPTS:
            with self.subTest(script=script):
                self.assertIs(
                    self.token_for(script, {}),
                    NOT_STARTED,
                    "no JUPYTER_PASSWORD must mean no JupyterLab",
                )

    def test_password_becomes_the_token(self) -> None:
        """Rule 2. The console builds the Connect URL from the pod env's
        JUPYTER_PASSWORD, so the token has to be that value verbatim."""
        for script in SCRIPTS:
            with self.subTest(script=script):
                self.assertEqual(
                    self.token_for(script, {"JUPYTER_PASSWORD": "s3cret-token"}),
                    "s3cret-token",
                )

    def test_disable_auth_starts_with_empty_token(self) -> None:
        """Rule 3. The documented opt-out, and the only way to get an empty
        token on purpose."""
        for script in SCRIPTS:
            with self.subTest(script=script):
                self.assertEqual(
                    self.token_for(script, {"JUPYTER_DISABLE_AUTH": "true"}),
                    "",
                )

    def test_disable_auth_requires_the_exact_string_true(self) -> None:
        """Rule 4. Truthy-ish values must not open a pod: an unauthenticated
        JupyterLab on the public proxy is a root shell for anyone with the URL,
        which is the hole TEM-89 closed."""
        for script in SCRIPTS:
            for value in ("1", "yes", "TRUE", "True", ""):
                with self.subTest(script=script, value=value):
                    self.assertIs(
                        self.token_for(script, {"JUPYTER_DISABLE_AUTH": value}),
                        NOT_STARTED,
                        f"JUPYTER_DISABLE_AUTH={value!r} must not disable auth",
                    )

    def test_disable_auth_takes_precedence_over_password(self) -> None:
        """Rule 5. Both set is documented as auth-off in the READMEs; the
        scripts must agree with the docs."""
        for script in SCRIPTS:
            with self.subTest(script=script):
                self.assertEqual(
                    self.token_for(
                        script,
                        {
                            "JUPYTER_PASSWORD": "s3cret-token",
                            "JUPYTER_DISABLE_AUTH": "true",
                        },
                    ),
                    "",
                )


POD = "https://abc123-8888.proxy.runpod.net"
COLAB = r"https://colab\.research\.google\.com"

# (description, env, {origin: accepted}). None instead of a dict means no
# allow_origin_pat flag at all, leaving only Jupyter's same-origin check.
ORIGIN_CASES = [
    ("pod's own proxy URL, prod and dev, ID case-folded",
     {"RUNPOD_POD_ID": "ABC123"},
     {POD: True,
      "https://abc123-8888.dev-proxy.runpod.net": True,
      "https://xyz789-8888.proxy.runpod.net": False,
      "https://abc123-8188.proxy.runpod.net": False,
      "https://xabc123-8888.proxy.runpod.net": False,
      "http://abc123-8888.proxy.runpod.net": False,
      POD + ".evil.com": False}),
    ("no pod ID", {}, None),
    ("empty pod ID", {"RUNPOD_POD_ID": ""}, None),
    ("regex metacharacters in pod ID are not spliced in",
     {"RUNPOD_POD_ID": "a.b|*"}, None),
    ("opt-in adds an origin and keeps the pod's own",
     {"RUNPOD_POD_ID": "abc123", "JUPYTER_ALLOW_ORIGIN_PAT": COLAB},
     {POD: True,
      "https://colab.research.google.com": True,
      "https://colab.research.google.com.evil.com": False,
      "https://xyz789-8888.proxy.runpod.net": False}),
    ("opt-in alone, without a pod ID",
     {"JUPYTER_ALLOW_ORIGIN_PAT": COLAB},
     {"https://colab.research.google.com": True,
      "https://colab.research.google.com.evil.com": False,
      POD: False}),
    ("opt-in alternation cannot escape the anchor",
     {"RUNPOD_POD_ID": "abc123", "JUPYTER_ALLOW_ORIGIN_PAT": "https://a\\.com|https://b\\.com"},
     {"https://a.com": True,
      "https://b.com": True,
      "https://a.com.evil.com": False}),
    # Jupyter's re.compile would raise at startup and take it down.
    ("invalid opt-in (`*` meaning any) is ignored, pod's own kept",
     {"RUNPOD_POD_ID": "abc123", "JUPYTER_ALLOW_ORIGIN_PAT": "*"},
     {POD: True,
      "https://colab.research.google.com": False}),
    ("invalid opt-in alone gives no flag",
     {"JUPYTER_ALLOW_ORIGIN_PAT": "*"}, None),
    # Valid alone, but Python 3.11+ rejects a global flag after the start.
    ("opt-in with (?i) is ignored, pod's own kept",
     {"RUNPOD_POD_ID": "abc123",
      "JUPYTER_ALLOW_ORIGIN_PAT": "(?i)" + COLAB},
     {POD: True,
      "https://colab.research.google.com": False}),
    ("unbalanced parens cannot break out of the anchored group",
     {"RUNPOD_POD_ID": "abc123",
      "JUPYTER_ALLOW_ORIGIN_PAT": "https://a\\.com)|(?:https://b\\.com"},
     {POD: True,
      "https://a.com.evil.com": False}),
]


class JupyterOriginContract(StartJupyterCase):
    """Rules for which browser origins JupyterLab accepts (STO-1385)."""

    def test_allowed_origins(self) -> None:
        """Rule 6. Only the pod's own :8888 proxy URL, plus whatever
        JUPYTER_ALLOW_ORIGIN_PAT names, may make cross-origin calls.
        re.match, not fullmatch: jupyter_server before the CVE-2026-40110 fix
        only anchors the start, so the pattern must anchor its own end."""
        for script in SCRIPTS:
            for desc, env, origins in ORIGIN_CASES:
                with self.subTest(script=script, case=desc):
                    pat = self.origin_pat_for(script, env)
                    if origins is None:
                        self.assertIsNone(pat)
                        continue
                    self.assertIsNotNone(pat)
                    # What Jupyter does in init_webapp; must not raise.
                    re.compile(pat)
                    for origin, accepted in origins.items():
                        self.assertEqual(
                            bool(re.match(pat, origin)), accepted, origin
                        )

if __name__ == "__main__":
    unittest.main()

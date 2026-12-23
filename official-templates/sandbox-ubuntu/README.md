### Runpod Sandbox — Ubuntu

**The default environment for Runpod Sandboxes.**

A small, general purpose Ubuntu 26.04 image for running untrusted or agent-generated code. Creating a sandbox without naming a template or an image gives you this one.

### What's included
- **Ubuntu 26.04 LTS** (Resolute), pinned by digest so every sandbox starts from an identical filesystem.
- **Python 3.14** with `pip`, `venv` and [`uv`](https://docs.astral.sh/uv/) for fast installs.
- **Node.js 24 LTS** with `npm`.
- **Build tooling**: `build-essential`, `git`, `curl`, `wget`, `jq`, `ripgrep`, `rsync`, `unzip`, `zip`.
- **`tmux`**, so a long-running command outlives the exec call that started it.
- **Unprivileged by default**: commands run as `user` (uid 1000) in `/home/user`.

### SSH

A sandbox created with `startSsh: true` and port `22/tcp` starts an SSH server for your account's key, so `ssh`, `scp`, `rsync` and `ssh -L` port forwarding work:

```bash
ssh user@<ip> -p <port>
rsync -a ./project/ user@<ip>:project/ -e 'ssh -p <port>'
```

Log in as `user`, with a key only: password and root logins are refused. Without `startSsh` no SSH server runs and nothing listens on port 22.

### What's deliberately absent
No nginx and no Jupyter. Sandboxes execute commands through the Runpod API rather than through a service inside the container, and the isolation boundary rejects images that need privileged mode or host devices. If you want those, run a Pod instead.

### Extending it

Install what you need at runtime into your home directory: `uv pip install`, `pip install --user`, `npm install -g --prefix ~/.local`, or download a release archive and unpack it. For a heavier or repeatedly used environment, build your own image on top of this one and register it as a sandbox template.

[![Watch the video](https://i3.ytimg.com/vi/JovhfHhxqdM/hqdefault.jpg)](https://www.youtube.com/watch?v=JovhfHhxqdM)

Run the latest ComfyUI with all dependencies pre-installed. On first boot, ComfyUI is copied to your workspace; it's ready when the logs show `ComfyUI is READY on port 8188`. ComfyUI-Manager keeps refreshing its node list for a few minutes after that; the UI does not wait for it.

pip's "A new release of pip is available" notice is turned off: pip is pinned in the image.

## Choosing a tag

```
runpod/comfyui:<release>-comfyui<comfyui version>-cuda<cuda version>
```

### ComfyUI version

| tag contains | ComfyUI |
|---|---|
| `-comfyuiv0.49.0` | 0.49.0 |
| `-comfyuiv0.48.0` | 0.48.0 |
| `-comfyuiv0.46.0` | 0.46.0 |
| `-comfyuiv0.45.0` | 0.45.0 |
| `-comfyuiv0.44.0` | 0.44.0 |

All have the same custom nodes and PyTorch. Pick `v0.49.0` for a new pod; the older tags are for workflows and custom nodes that have
not caught up yet.

Don't update ComfyUI inside a running pod; redeploy on the tag you want. Your
models, outputs, settings and custom nodes live on the volume and are kept,
in both directions.

### CUDA version

| tag ends in | PyTorch | use it on |
|---|---|---|
| `-cuda12.8` | 2.10.0, CUDA 12.8 | any GPU on a host with a 12.8 or newer driver |
| `-cuda13.0` | 2.10.0, CUDA 13.0 | hosts with a 13.0 or newer driver |
| `-cuda13.2` | 2.13.0, CUDA 13.2 | hosts with a 13.2 or newer driver; no Volta (V100) |
| `-cuda13.3` | 2.13.0, CUDA 13.3 | hosts with a 13.0 or newer driver (CUDA forward compatibility); no Volta (V100) |

`-cuda13.2` and `-cuda13.3` are on a newer PyTorch because there is no CUDA
13.2 build older than 2.12, and their torchaudio is the CPU build. PyTorch has
no CUDA 13.3 build, so `-cuda13.3` carries the same PyTorch as `-cuda13.2`;
only the CUDA toolkit that custom nodes compile against is newer.

Pick `-cuda12.8` unless you need CUDA 13: a CUDA 13 pod will not start on a
host whose driver is older than the tag. The exception is datacenter GPUs (A40,
A100, H100, L40S…): there the image switches on NVIDIA's CUDA
forward-compatibility layer by itself and ComfyUI starts anyway. Consumer GPUs
(RTX 3090, RTX 5090…) don't support it. The `CUDA forward compat:` line in the
startup log says which case you are in; if it says `UNAVAILABLE`, redeploy on a
host with a newer driver. `DISABLE_CUDA_COMPAT=1` makes startup leave CUDA
setup alone: it neither switches the layer on nor removes it.

## Upgrading from a previous version

Pods created with the older (CUDA 12.4) template are migrated once, on the next
boot: ComfyUI and the bundled custom nodes move to the versions pinned in the
image, and the venv to the tag's CUDA version. Models, inputs, outputs,
settings and your own custom nodes are kept. The first start may take a few
extra minutes.

### The ComfyUI-Manager interface has changed

ComfyUI-Manager 4.x replaces the **Manager** button with the Nodes Manager built
into ComfyUI, opened from the **Extensions** icon at the top right of the
canvas. **Update ComfyUI** moved to the help menu (**?** at the bottom of the
sidebar); the image still refuses it, since the version belongs to the tag.
Snapshots have no screen in the new interface; the files and API endpoints
remain.

For the old interface, add `--enable-manager-legacy-ui` to
`/workspace/runpod-slim/comfyui_args.txt` and restart the pod. Settings,
snapshots and custom nodes carry over either way.

Installing from a git URL or a pip package is no longer governed by
`security_level`, but by `allow_git_url_install` and `allow_pip_install` (see
[ComfyUI access](#comfyui-8188)).

## Virtual environments on the volume

Packages installed at runtime (custom node requirements, your own
`pip install`) go into a per-CUDA venv on the volume:
`/workspace/runpod-slim/ComfyUI/.venv-cu128`, `.venv-cu130`, `.venv-cu132`
(`-cuda13.2` and `-cuda13.3` share it, as they have the same PyTorch).

When you switch a volume to another tag, the first start creates that tag's
venv from the previous one (hard links, so seconds and no extra space) and
re-checks your custom nodes' requirements. CUDA-specific packages (xformers,
triton, sageattention, onnxruntime-gpu, nunchaku) and packages installed from a
URL or path are dropped; node requirements get rebuilt for the new tag, and the
startup log prints the command listing hand-installed ones to reinstall. The
old venv is kept so you can go back; delete it to free space.

On a Global Volume, `/workspace` does not keep file permissions, so the venv
can't live there. ComfyUI, models and outputs stay on the volume, and the venv
is built on container disk at `/opt/comfyui-venvs/` on every start, with your
custom nodes' `requirements.txt`. Packages you install by hand with `pip`, and
whatever a node's `install.py` installs, are not kept across restarts there:
those nodes come back without their dependencies until you reinstall them.
Each new image tag copies all of ComfyUI to the volume again, as long as the
first start. Git also refuses repos on a Global Volume, so
updating ComfyUI from ComfyUI-Manager and installing nodes from a git URL fail,
and some custom nodes that copy files on start fail to load. Install nodes from
the registry in ComfyUI-Manager, or use a network volume if you need these.

If you restore `/workspace` from your own snapshot rather than a network
volume, take it after one start on the new tag, or every pod repeats the
migration.

If you used `-cuda13.0` before it had its own venv, delete
`/workspace/runpod-slim/ComfyUI/.venv-cu128` before switching to `-cuda12.8`.

## Access

Every `/http` port is reachable by anyone with the pod's proxy URL, so each one
needs a password. Without its password a service does not start, and the pod
log says why. Passwords are never logged.

| port | service | password variable | without a password |
|---|---|---|---|
| `8188` | ComfyUI | `COMFYUI_PASSWORD` (12+ characters) | not started |
| `8080` | FileBrowser, rooted at `/workspace` | `FILEBROWSER_PASSWORD` (12+ characters) | not started |
| `8888` | JupyterLab, rooted at `/workspace` | `JUPYTER_PASSWORD` | not started, unless `JUPYTER_DISABLE_AUTH=true` |

- `22`: SSH, key only (set `PUBLIC_KEY`, or add an SSH key to your Runpod account). No root password is generated.

### ComfyUI (`8188`)

ComfyUI listens only inside the pod; port 8188 is a proxy that checks
`COMFYUI_PASSWORD` on every request, including the websocket.

- **Browser:** open the `:8188` URL and sign in with any username and
  `COMFYUI_PASSWORD`, or open `https://<pod-id>-8188.proxy.runpod.net/?token=<COMFYUI_PASSWORD>`
  once to skip the prompt.
- **API clients:** send `Authorization: Bearer <COMFYUI_PASSWORD>`, or Basic
  auth with any username. Without it: `401`.
- After 10 wrong passwords in a row, the proxy answers `429` until attempts
  slow to one a second. Signed-in browsers keep working.
- Pages on other sites cannot call this ComfyUI from a visitor's browser.
  Links to the UI still work, and non-browser clients are not affected.

`--listen` and `--port` in `comfyui_args.txt` are ignored with a warning.

ComfyUI-Manager is set on every start to `security_level = normal`,
`allow_git_url_install = False`, `allow_pip_install = False`,
`allow_flagged_nodepack_install = False`: installing from the registry works;
from a git URL or pip package name does not, and neither does a node version
the registry has flagged. To allow one flagged pack on purpose, add its
registry ID to `user/__manager/nodepack-whitelist.list` (ComfyUI v0.48.0 and
later).

### FileBrowser (`8080`)

[FileBrowser Quantum](https://github.com/gtsteffaniak/filebrowser). Sign in as
`admin` with `FILEBROWSER_PASSWORD`, which is reset on every start (this also
replaces the old `adminadmin12` default). The one-time "A new database was
created on startup" notice is expected on a new volume or after upgrading.

Upgrading from classic FileBrowser starts with a new FileBrowser database: the
old `filebrowser.db` and `.filebrowser.json` are moved to
`/workspace/runpod-slim/filebrowser-old`, which you can delete. Images
3.0.0–4.0.0 imported the old database instead, which left admin unable to
download, upload or delete; the first start on this image moves that import
there too, with any FileBrowser users, settings and share links made since. To
keep them (e.g. you already fixed admin's permissions), delete `filebrowser.db`
before upgrading. Classic users other than `admin` and share links are not
carried over; recreate them in FileBrowser. Models, inputs and outputs are not
touched.

If you already deleted `filebrowser.db` and still cannot download, delete
`/workspace/runpod-slim/filebrowser.sqlite*` and restart the pod.

### JupyterLab (`8888`)

`JUPYTER_PASSWORD` is the login token; "Start Jupyter notebook" sets it for
you. With `JUPYTER_DISABLE_AUTH=true`, anyone with the URL gets a root shell.

Browser pages may call JupyterLab only from the pod's own `:8888` proxy URL.
Pages on other origins, including this pod's `:8188` and `:8080`, get `404`
on API calls and `403` on kernel and terminal websockets. There is no
setting to allow more; open JupyterLab from its `:8888` URL instead.
Non-browser clients are not affected.

If something else already holds port 8888, JupyterLab exits (see
`/jupyter.log`) instead of moving to another port the proxy can't reach.

### Civicomfy 2.0

Civicomfy moved from 1.x to 2.0, a rewrite with a new interface (Discover,
Library, Create, Gallery). Search works again: 1.x searched Civitai with a
shared key that Civitai revoked, so its search found nothing.

- **Civitai site.** 2.0 searches `civitai.red`, the full catalogue, by default;
  1.x used `civitai.com`, the SFW site. Switch it in Civicomfy's **Settings**, or
  set the `CIVITAI_HOST` environment variable to `civitai.com`.
- **API key.** A key saved in the browser by 1.x moves to the pod the first time
  you open Civicomfy 2.0, unless Civitai refuses it. You can also set
  `CIVITAI_API_KEY`. 2.0 keeps the key, its settings and download history in
  `ComfyUI/user/__civicomfy`, which survives image upgrades; 1.x history did
  not, so it starts empty.
- **Download folders.** Downloads go to ComfyUI's model folders. A folder can no
  longer be typed in or chosen from the browser, and **Choose folder…** and
  **Show in folder** don't work on a pod. To download elsewhere, add the folder
  to `extra_model_paths.yaml` or set `CIVICOMFY_MODELS_DIR`.

## Pre-installed custom nodes

- ComfyUI-KJNodes
- Civicomfy
- ComfyUI-RunpodDirect

ComfyUI-RunpodDirect only takes download actions from the ComfyUI page: its
`POST` routes under `/server_download/` answer `403` to scripts that don't send
`Sec-Fetch-Site: same-origin`. `GET` routes such as `status` are unchanged. It
saves only into `ComfyUI/models` (after resolving symlinks, so
`extra_model_paths.yaml` targets or symlinks to a shared `/workspace/models`
get `400`) and refuses executable extensions (`.py`, `.sh`, `.so`…).

ComfyUI-Manager is the `comfyui_manager` pip package in the image, not a custom
node. An old copy under `custom_nodes` is ignored; the boot log says where it is.

## Custom Arguments

Edit `/workspace/runpod-slim/comfyui_args.txt` (one arg per line):

```
--max-batch-size 8
--preview-method auto
```

ComfyUI starts without CORS headers. If your own site needs to call it, add
`--enable-cors-header https://your.site`.

## SageAttention

All tags ship [SageAttention](https://github.com/thu-ml/SageAttention) 2.2.0, prebuilt by [runpod/sageattention](https://github.com/runpod/sageattention). It is off by default; add `--use-sage-attention` to `comfyui_args.txt` and restart.

| compute capability | GPUs |
|---|---|
| 8.0 | A100 |
| 8.6 | A40, RTX A6000, RTX 3090 |
| 8.9 | L40S, L4, RTX 4090, RTX 6000 Ada |
| 9.0 | H100, H200 |
| 12.0 | RTX 5090, RTX PRO 6000 Blackwell |

Other GPUs (B200, B300, V100, T4…) fall back to PyTorch attention with a warning.

Don't `pip install sageattention`: PyPI has the old 1.x, and any SageAttention in the ComfyUI venv takes precedence. The startup log names it and, if older, gives the `pip uninstall` command.

## Directory Structure

- `/workspace/runpod-slim/ComfyUI`: ComfyUI install
- `/workspace/runpod-slim/ComfyUI/user/__manager/config.ini`: ComfyUI-Manager settings
- `/workspace/runpod-slim/comfyui_args.txt`: ComfyUI args
- `/workspace/runpod-slim/filebrowser.sqlite`: FileBrowser DB

## Source Code

[github.com/runpod/containers](https://github.com/runpod/containers/tree/main/official-templates/comfyui)

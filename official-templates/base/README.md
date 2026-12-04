### Runpod Base

**A lean, flexible starting point for machine learning workflows.**

The Runpod Base images provide a clean, developer friendly environment for everything from quick experiments to production, supporting both GPU and CPU-only workloads. Use them standalone for a preconfigured workspace, or as the foundation for your own images.

### What's included
- **Multiple Python versions**: 3.10–3.13 preinstalled; 3.12 is the default.
- **ML ready**: Essential libraries for scientific computing, computer vision, and machine learning, plus SLURM support.
- **Developer friendly**: SSH server preconfigured for seamless remote development and debugging.
- **Smart workspace**: Optimized directory structure and package caches for faster dependency installation.
- **Performance tuned**: Environment variables and cache strategies optimized for faster builds and execution.
- **Jupyter ready (optional)**: Notebook and JupyterLab with widgets/extensions. Set `JUPYTER_PASSWORD` and it becomes the login token; omit it and JupyterLab does not start. `JUPYTER_DISABLE_AUTH=true` runs it with no password and takes precedence over `JUPYTER_PASSWORD` — the `:8888` proxy URL is public, so anyone with it gets a root shell.

> **Python 3.9 removed.** It reached end-of-life (Oct 2025) and no longer gets a security-patched pip, so runpod/base now ships Python 3.11–3.13. To migrate: recreate any 3.9 virtualenv with a supported interpreter (`python3.12 -m venv .venv`) and reinstall your dependencies. The default `python`, `pip` and `python3` point to 3.12, so plain `python ...` keeps working.

> **Ubuntu 22.04 and Python 3.10 removed.** `-ubuntu2204` tags are no longer built; the last published ones stay pullable but get no updates. Python 3.10 went with it — it was only shipped as 22.04's system interpreter. To migrate, swap `ubuntu2204` for `ubuntu2404` in your tag (same CUDA version, same default Python 3.12) and recreate any 3.10 virtualenv as above. The CPU-only image is also available on Ubuntu 26.04 (`-ubuntu2604`); CUDA images stay on 24.04 until NVIDIA ships 26.04 builds of these CUDA versions.

> **`python3` and apt packages.** `python`, `python3` and `pip` all point to 3.12. Packages installed with `apt install python3-*` are built for the Ubuntu release's own interpreter and are only importable from `/usr/bin/python3` — 3.14 on 26.04 (on 24.04 that is 3.12 itself). Python 3.11–3.13 don't see them, so for those use `pip install`. The same goes for scripts starting with `#!/usr/bin/env python3` that need an apt-installed module: run them with `/usr/bin/python3`. On 26.04 the image has no `add-apt-repository`; add a PPA by hand, or `apt-get install software-properties-common`.

> **CUDA images: smaller toolkit install.** The CUDA images used to be up to 5.3 GB larger than needed. The toolkit is the same as NVIDIA's `cudnn-devel` image: `nvcc`, headers, every shared library, the cuDNN/NCCL dev files and Nsight Compute (`ncu`), at the versions the tag names. The **static libraries** (`lib*_static.a`, 1.3–2.4 GB; `libcudart_static.a` is kept) are left out. To get one back, reinstall its package at the installed version, e.g. `apt-get install --reinstall "libcufft-dev-12-8=$(dpkg-query -W -f='${Version}' libcufft-dev-12-8)"`. Without the `=version`, apt moves the library to the newest patch release instead.
>
> Also left out: the `cuda-gdb` TUI builds for Python 3.8–3.10 (not installed in the image; the 3.11/3.12 builds stay) and the CUPTI HTML docs. In every image, the static archives of the FFmpeg, x264/Xvid and BLAS/LAPACK/ATLAS `-dev` packages are not unpacked either; `apt-get install --reinstall <package>` brings one back.
>
> CUDA packages also no longer move to a newer patch release than the tag names (12.9.0 used to ship parts of 12.9.1).
>
> The devel image's `NV_*_DEV*` build variables (such as `NV_CUDNN_PACKAGE_DEV` and `NV_LIBNCCL_DEV_PACKAGE`) are no longer set; runtime variables such as `CUDA_VERSION`, `NV_CUDNN_VERSION` and `NVIDIA_REQUIRE_CUDA` are unchanged. A Dockerfile that installs `${NV_..._DEV_PACKAGE}` needs the package name written out.
>
> `LD_LIBRARY_PATH` is now `/usr/local/nvidia/lib:/usr/local/nvidia/lib64`, without `/usr/local/cuda/lib64`. The CUDA libraries are still found through the loader cache (`/etc/ld.so.conf.d`). On `LD_LIBRARY_PATH` they took priority over the CUDA libraries that pip wheels bring, so a PyTorch in a virtualenv could mix two cuBLAS versions and fail. A library you add to `/usr/local/cuda/lib64` yourself needs `ldconfig` afterwards.
>
> The `cuda-compat-*` package is held at the version NVIDIA's image ships, also after `apt-get upgrade`. Newer forward-compatibility libraries break CUDA on GeForce/RTX hosts (error 804). See Troubleshooting below.

### Troubleshooting (CUDA images)

Quick check of what the image and the host provide:

```bash
nvidia-smi --query-gpu=name,driver_version --format=csv
nvcc --version | tail -n 2
echo "CUDA_VERSION=$CUDA_VERSION LD_LIBRARY_PATH=$LD_LIBRARY_PATH"
ldconfig -p | grep -E 'libcuda\.so\.1|libcublas\.so\.|libcudnn\.so\.'
apt-mark showhold
```

- **`cannot find -lcublas_static`** (or another `-l<lib>_static`), or CMake cannot find `CUDA::<lib>_static`: the static library is not in the image. Reinstall its package at the installed version, e.g. `apt-get install --reinstall "libcublas-dev-12-9=$(dpkg-query -W -f='${Version}' libcublas-dev-12-9)"`. Look up the package name with `dpkg -l '*-dev-*' | grep -i cublas`.
- **Empty `${NV_..._DEV_PACKAGE}` in your Dockerfile** (`apt-get install` with no package, or `Unable to locate package`): write the package name and version out, e.g. `libnccl-dev`.
- **`error while loading shared libraries: libfoo.so: cannot open shared object file`** for a library you placed in `/usr/local/cuda/lib64`: run `ldconfig`, or add the directory to `LD_LIBRARY_PATH` for that one program only. Setting `LD_LIBRARY_PATH=/usr/local/cuda/lib64` globally brings back the cuBLAS mix-up described above.
- **`CUBLAS_STATUS_INVALID_VALUE` on BF16 matmuls in a virtualenv** (Ampere and newer): something put `/usr/local/cuda/lib64` back on `LD_LIBRARY_PATH`. Check `echo $LD_LIBRARY_PATH` and remove it.
- **Static link of FFmpeg, x264/Xvid or BLAS/LAPACK fails** (`cannot find -lavcodec` with `-static`): reinstall the `-dev` package, e.g. `apt-get install --reinstall libavcodec-dev`.
- **`nvcc --version` shows an older patch than before** (12.9.0 instead of 12.9.1): expected, the toolkit now matches the tag. `apt-get upgrade` in the pod moves it forward.
- **`CUDA error 804: forward compatibility was attempted on non supported HW`**, or `torch.cuda.is_available()` is `False` on a GeForce/RTX card: the `cuda-compat` package was unheld and upgraded. GeForce/RTX cards do not support forward compatibility, so on them it is safe to remove it: `apt-get remove 'cuda-compat-*'`. On data-center GPUs (A100, H100, ...) redeploy the pod instead. To prevent this, don't run `apt-mark unhold` on `cuda-compat-*`.

### Available configurations
- **Ubuntu**: 24.04 (Noble); CPU-only also on 26.04 (Resolute)
- **CUDA**: 12.8.1, 12.9.0, 13.0.0, and 13.2.0 (Ubuntu 24.04)

Need something more specialized? Explore the templates in `official-templates` for ROCm, PyTorch, and more.

<div class="base-images">

## Generated Images

### Base Images (CPU-Only, No GPU Drivers):
- Ubuntu 24.04: `runpod/base:<template-tag>-ubuntu2404`
- Ubuntu 26.04: `runpod/base:<template-tag>-ubuntu2604`

### CUDA Images (GPU Required) by Version:
- 12.8.1:
    - Ubuntu 24.04: `runpod/base:<template-tag>-cuda1281-ubuntu2404`
- 12.9.0:
    - Ubuntu 24.04: `runpod/base:<template-tag>-cuda1290-ubuntu2404`
- 13.0.0:
    - Ubuntu 24.04: `runpod/base:<template-tag>-cuda1300-ubuntu2404`
- 13.2.0:
    - Ubuntu 24.04: `runpod/base:<template-tag>-cuda1320-ubuntu2404`
</div>

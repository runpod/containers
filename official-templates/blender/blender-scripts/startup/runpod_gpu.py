"""Render Cycles on the GPU in every Blender this image starts.

Blender's defaults are CPU everywhere: the Cycles device preference is "None"
and each scene's device is CPU. On a GPU Pod that wastes the GPU, and a model
driving Blender over MCP rarely thinks to change it. So this picks OptiX, else
CUDA, and moves scenes to the GPU: once Cycles has loaded in the UI Blender,
whenever a file loads, and when a render starts. render_job.py also calls
use_gpu() itself before rendering, rather than relying on a handler that runs
once the render has begun.

BLENDER_CYCLES_DEVICE=OPTIX, CUDA or CPU overrides the choice. CPU leaves
everything as Blender has it.

Loaded from BLENDER_SYSTEM_SCRIPTS/startup by every Blender process, the GUI
one and `blender -b` alike.
"""

import os
import sys

import bpy
from bpy.app.handlers import persistent

GPU_TYPES = ("OPTIX", "CUDA")


def _cycles_prefs():
    addon = bpy.context.preferences.addons.get("cycles")
    return addon.preferences if addon else None


def configure_devices() -> str | None:
    """Select the best GPU device type. Returns it, "CPU", or None when Cycles
    isn't loaded yet."""
    wanted = os.environ.get("BLENDER_CYCLES_DEVICE", "").strip().upper()
    if wanted == "CPU":
        return "CPU"
    prefs = _cycles_prefs()
    if prefs is None:
        return None
    for device_type in (wanted,) if wanted in GPU_TYPES else GPU_TYPES:
        try:
            prefs.compute_device_type = device_type
        except TypeError:
            continue
        prefs.refresh_devices()
        if any(d.type == device_type for d in prefs.devices):
            for d in prefs.devices:
                d.use = d.type == device_type
            return device_type
    prefs.compute_device_type = "NONE"
    _warn_cpu_once()
    return "CPU"


_warned = False


def _warn_cpu_once():
    global _warned
    if not _warned:
        _warned = True
        print("runpod_gpu: no OptiX or CUDA device found, Cycles renders on the CPU",
              file=sys.stderr)


def use_gpu(scenes) -> str | None:
    """Configure the device and put `scenes` on it. Returns what
    configure_devices() chose."""
    device_type = configure_devices()
    if device_type in GPU_TYPES:
        for scene in scenes:
            scene.cycles.device = "GPU"
    return device_type


@persistent
def _on_load(*_args):
    use_gpu(bpy.data.scenes)


@persistent
def _on_render(scene, *_args):
    use_gpu([scene])


# Timers only run in the UI Blender, where the startup scene is already loaded
# when this first fires. Retries until the Cycles add-on is registered, which
# happens after startup scripts.
_STARTUP_TRIES = 60


def _on_ui_ready():
    global _STARTUP_TRIES
    if use_gpu(bpy.data.scenes) is None and _STARTUP_TRIES > 0:
        _STARTUP_TRIES -= 1
        return 1.0
    return None


def register():
    if not bpy.app.background:
        bpy.app.timers.register(_on_ui_ready, first_interval=1.0, persistent=True)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)
    if _on_render not in bpy.app.handlers.render_init:
        bpy.app.handlers.render_init.append(_on_render)


def unregister():
    if bpy.app.timers.is_registered(_on_ui_ready):
        bpy.app.timers.unregister(_on_ui_ready)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    if _on_render in bpy.app.handlers.render_init:
        bpy.app.handlers.render_init.remove(_on_render)

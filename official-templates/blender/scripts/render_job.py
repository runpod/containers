"""Render one Serverless job. Runs inside `blender -b`, started by handler.py:

    blender -b [scene.blend] --python-exit-code 1 --python render_job.py -- job.json

job.json holds the settings runpod_blender_job.parse_job returned, plus
`script_path` and `output_dir`. The job's script runs first, then the frames
are rendered into output_dir and listed in output_dir/manifest.json.

The Cycles device is chosen by runpod_gpu, the startup script every Blender in
this image loads. It is applied here, after the job's script and before the
first frame, and the device reported is the one Cycles was set to render on.
"""

import json
import os
import sys
import time

import bpy
import runpod_gpu


def main() -> None:
    with open(sys.argv[sys.argv.index("--") + 1], encoding="utf-8") as f:
        job = json.load(f)

    if job.get("script_path"):
        with open(job["script_path"], encoding="utf-8") as f:
            code = compile(f.read(), "job script", "exec")
        exec(code, {"__name__": "__main__", "bpy": bpy})

    scene = bpy.context.scene
    scene.render.engine = job["engine"]
    if job.get("samples"):
        if job["engine"] == "CYCLES":
            scene.cycles.samples = job["samples"]
        else:
            scene.eevee.taa_render_samples = job["samples"]
    if job.get("resolution"):
        scene.render.resolution_x, scene.render.resolution_y = job["resolution"]
        scene.render.resolution_percentage = 100
    # A .blend saved for video or multilayer EXR output offers only that format
    # until media_type is IMAGE; frames are always written as still images.
    scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = job["format"]

    if job["engine"] == "CYCLES":
        chosen = runpod_gpu.use_gpu([scene])
        device = chosen if scene.cycles.device == "GPU" and chosen else "CPU"
    else:
        device = "GPU"

    frames = job.get("frames") or [scene.frame_current]
    files = []
    started = time.monotonic()
    for frame in frames:
        scene.frame_set(frame)
        name = f"frame_{frame:04d}.{job['extension']}"
        scene.render.filepath = os.path.join(job["output_dir"], name)
        bpy.ops.render.render(write_still=True)
        files.append({"frame": frame, "filename": name})

    manifest = {
        "files": files,
        "engine": job["engine"],
        "device": device,
        "render_seconds": round(time.monotonic() - started, 2),
    }
    with open(os.path.join(job["output_dir"], "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f)


main()

"""Serverless worker: render a job with headless Blender and return the frames.

Each job runs in its own `blender -b` process (render_job.py), so one job's
scene or a crash never leaks into the next. Input is documented in
runpod_blender_job.py.

Frames come back base64-encoded in the response, or as bucket URLs when
BUCKET_ENDPOINT_URL, BUCKET_ACCESS_KEY_ID and BUCKET_SECRET_ACCESS_KEY are set.
Responses have a size limit, so set a bucket for large images or many frames.

Env:
  BLENDER_JOB_TIMEOUT   seconds one job may render before it is stopped
                        (default 3600)
  BLENDER_MAX_BLEND_MB  largest .blend blend_url may download (default 2048)
"""

import base64
import json
import os
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import runpod
from runpod.serverless.utils import rp_upload

from runpod_blender_job import JobInputError, parse_job

HERE = Path(__file__).resolve().parent
BLENDER = os.environ.get("BLENDER_BIN", "/usr/local/bin/blender")
JOB_TIMEOUT = int(os.environ.get("BLENDER_JOB_TIMEOUT") or 3600)
MAX_BLEND_BYTES = int(os.environ.get("BLENDER_MAX_BLEND_MB") or 2048) * 1024 * 1024
LOG_TAIL_LINES = 40


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "runpod-blender-worker"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        size = 0
        while chunk := resp.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_BLEND_BYTES:
                raise JobInputError(
                    f"blend_url is larger than {MAX_BLEND_BYTES // (1024 * 1024)} MB "
                    "(BLENDER_MAX_BLEND_MB)"
                )
            out.write(chunk)


def _bucket_configured() -> bool:
    return all(
        os.environ.get(name)
        for name in ("BUCKET_ENDPOINT_URL", "BUCKET_ACCESS_KEY_ID", "BUCKET_SECRET_ACCESS_KEY")
    )


def _tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-LOG_TAIL_LINES:])


def render(job_id: str, job: dict, workdir: Path) -> dict:
    output_dir = workdir / "out"
    output_dir.mkdir()
    cmd = [BLENDER, "-b"]

    if job["blend_url"]:
        blend = workdir / "scene.blend"
        _download(job["blend_url"], blend)
        cmd.append(str(blend))
    elif job["blend_bytes"]:
        blend = workdir / "scene.blend"
        blend.write_bytes(job["blend_bytes"])
        cmd.append(str(blend))

    settings = {k: v for k, v in job.items() if k not in ("blend_bytes", "script")}
    settings["output_dir"] = str(output_dir)
    if job["script"]:
        script_path = workdir / "job_script.py"
        script_path.write_text(job["script"], encoding="utf-8")
        settings["script_path"] = str(script_path)
    job_file = workdir / "job.json"
    job_file.write_text(json.dumps(settings), encoding="utf-8")

    cmd += ["--python-exit-code", "1", "--python", str(HERE / "render_job.py"), "--", str(job_file)]
    try:
        proc = subprocess.run(
            cmd, cwd=workdir, capture_output=True, text=True, timeout=JOB_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        return {"error": f"render did not finish within {JOB_TIMEOUT}s (BLENDER_JOB_TIMEOUT)"}

    manifest_file = output_dir / "manifest.json"
    if proc.returncode != 0 or not manifest_file.is_file():
        return {
            "error": f"Blender exited with code {proc.returncode}",
            "log": _tail(proc.stdout + "\n" + proc.stderr),
        }

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    images = []
    upload = _bucket_configured()
    for item in manifest["files"]:
        path = output_dir / item["filename"]
        if upload:
            url = rp_upload.upload_image(job_id, str(path))
            images.append({**item, "type": "url", "data": url})
        else:
            data = base64.b64encode(path.read_bytes()).decode("ascii")
            images.append({**item, "type": "base64", "data": data})

    return {
        "images": images,
        "engine": manifest["engine"],
        "device": manifest["device"],
        "render_seconds": manifest["render_seconds"],
    }


def handler(event):
    try:
        job = parse_job(event.get("input"))
    except JobInputError as err:
        return {"error": str(err)}

    workdir = Path(tempfile.mkdtemp(prefix="blender-job-"))
    try:
        return render(event.get("id", "local"), job, workdir)
    except JobInputError as err:
        return {"error": str(err)}
    except (urllib.error.URLError, TimeoutError) as err:
        return {"error": f"could not download blend_url: {err}"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    runpod.serverless.start({"handler": handler})

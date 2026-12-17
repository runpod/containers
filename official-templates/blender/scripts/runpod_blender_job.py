"""Validate a Serverless render job's input and turn it into render settings.

Standard library only, so the unit tests load it without the runpod SDK.

Input (every field optional, but a job needs `script`, `blend_url` or
`blend_base64`, or there is nothing to render):

  script         Python run inside Blender before rendering, e.g. to build or
                 change the scene. `bpy` is already imported.
  blend_url      http(s) URL of a .blend file to open first.
  blend_base64   the .blend file itself, base64-encoded. Not with blend_url.
  engine         CYCLES or BLENDER_EEVEE. Default: the .blend's engine if it is
                 one of those, else CYCLES (always CYCLES for script-only jobs).
  samples        render samples, 1-65536. Default: the scene's.
  resolution     [width, height], each 1-16384. Default: the scene's.
  frames         frame numbers to render, at most MAX_FRAMES. Default: the
                 scene's current frame.
  format         PNG (default), JPEG or OPEN_EXR.
"""

import base64
import binascii
import urllib.parse

ENGINES = ("CYCLES", "BLENDER_EEVEE")
FORMATS = {"PNG": "png", "JPEG": "jpg", "OPEN_EXR": "exr"}
MAX_FRAMES = 1000
MAX_SAMPLES = 65536
MAX_RESOLUTION = 16384

FIELDS = frozenset(
    {"script", "blend_url", "blend_base64", "engine", "samples", "resolution", "frames", "format"}
)


class JobInputError(ValueError):
    """The job input is invalid. The message is safe to return to the caller."""


def _int_in_range(value, name: str, low: int, high: int) -> int:
    # bool is an int subclass; `true` is never a frame or a sample count.
    if isinstance(value, bool) or not isinstance(value, int):
        raise JobInputError(f"{name} must be an integer")
    if not low <= value <= high:
        raise JobInputError(f"{name} must be between {low} and {high}")
    return value


def parse_job(job_input) -> dict:
    if not isinstance(job_input, dict):
        raise JobInputError("input must be a JSON object")

    unknown = sorted(set(job_input) - FIELDS)
    if unknown:
        raise JobInputError(f"unknown input fields: {', '.join(unknown)}")

    script = job_input.get("script")
    if script is not None and (not isinstance(script, str) or not script.strip()):
        raise JobInputError("script must be a non-empty string")

    blend_url = job_input.get("blend_url")
    blend_base64 = job_input.get("blend_base64")
    if blend_url is not None and blend_base64 is not None:
        raise JobInputError("give blend_url or blend_base64, not both")
    if blend_url is not None:
        parsed = urllib.parse.urlparse(blend_url) if isinstance(blend_url, str) else None
        if parsed is None or parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise JobInputError("blend_url must be an http(s) URL")
    blend_bytes = None
    if blend_base64 is not None:
        if not isinstance(blend_base64, str):
            raise JobInputError("blend_base64 must be a base64 string")
        try:
            blend_bytes = base64.b64decode(blend_base64, validate=True)
        except (binascii.Error, ValueError):
            raise JobInputError("blend_base64 is not valid base64") from None
        if not blend_bytes:
            raise JobInputError("blend_base64 is empty")

    if script is None and blend_url is None and blend_bytes is None:
        raise JobInputError("nothing to render: give script, blend_url or blend_base64")

    if "engine" in job_input:
        engine = job_input["engine"]
        if engine not in ENGINES:
            raise JobInputError(f"engine must be one of {', '.join(ENGINES)}")
    elif blend_url is None and blend_bytes is None:
        engine = "CYCLES"
    else:
        engine = None

    fmt = job_input.get("format", "PNG")
    if fmt not in FORMATS:
        raise JobInputError(f"format must be one of {', '.join(FORMATS)}")

    samples = job_input.get("samples")
    if samples is not None:
        samples = _int_in_range(samples, "samples", 1, MAX_SAMPLES)

    resolution = job_input.get("resolution")
    if resolution is not None:
        if not isinstance(resolution, list) or len(resolution) != 2:
            raise JobInputError("resolution must be [width, height]")
        resolution = [
            _int_in_range(resolution[0], "resolution width", 1, MAX_RESOLUTION),
            _int_in_range(resolution[1], "resolution height", 1, MAX_RESOLUTION),
        ]

    frames = job_input.get("frames")
    if frames is not None:
        if not isinstance(frames, list) or not frames:
            raise JobInputError("frames must be a non-empty list of frame numbers")
        if len(frames) > MAX_FRAMES:
            raise JobInputError(f"at most {MAX_FRAMES} frames per job")
        frames = [_int_in_range(f, "frame", -1_048_574, 1_048_574) for f in frames]
        if len(set(frames)) != len(frames):
            raise JobInputError("frames must not repeat")

    return {
        "script": script,
        "blend_url": blend_url,
        "blend_bytes": blend_bytes,
        "engine": engine,
        "format": fmt,
        "extension": FORMATS[fmt],
        "samples": samples,
        "resolution": resolution,
        "frames": frames,
    }

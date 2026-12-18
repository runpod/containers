### Runpod Blender

**Headless [Blender](https://www.blender.org/) on a GPU: render with Cycles (OptiX) and EEVEE, let an AI model build and render scenes over MCP, or run it as a Serverless render worker.**

Built on our base image, which provides SSH and JupyterLab. There is no Blender window in the browser. Blender runs headless and you drive it from an AI client, from scripts, or with Serverless jobs.

### What's included

- **Blender 5.3.1**: the official Linux build, in `/opt/blender` (`blender` is on `PATH`), outside `/workspace`, so a volume does not hide it.
- **GPU rendering by default**: Cycles uses OptiX, or CUDA when OptiX is not available, and scenes render on the GPU instead of Blender's CPU default. Blender ships its own kernels and uses the host's NVIDIA driver, so there is no CUDA toolkit. To choose the device, set `BLENDER_CYCLES_DEVICE` to `OPTIX`, `CUDA` or `CPU`.
- **An MCP endpoint for AI clients**: [Blender MCP](https://github.com/ahujasid/blender-mcp) (`mcp-for-blender` 2.6.4, GPL-3.0) runs inside Blender and is served over HTTP on port 8000.
- **A Serverless handler** that renders a script or a `.blend` file and returns the frames.

### Use it from an AI client (Pod)

1. Set `BLENDER_MCP_TOKEN` to a random secret of at least 16 characters, and expose HTTP port 8000. Without a valid token the endpoint does not start, because it runs any Python it receives inside Blender.
2. Start the Pod. The log prints the endpoint URL: `https://<pod-id>-8000.proxy.runpod.net/mcp`.
3. Add it to your client. With Claude Code:

   ```bash
   claude mcp add --transport http blender https://<pod-id>-8000.proxy.runpod.net/mcp \
     --header "Authorization: Bearer <BLENDER_MCP_TOKEN>"
   ```

4. Ask for a scene, for example: *"Build a low-poly island at sunset and render it through the camera."*

The model gets `get_scene_info`, `execute_blender_code`, `look` (an image of the viewport or a quick render through the camera), `search_assets` and `import_asset`. Assets come from Poly Haven (free, CC0); sources that need an API key are off. Tools that call paid third-party services are not served, and telemetry is off. For a full-quality render, ask the model to render with `execute_blender_code` into `/workspace`, then download the file from JupyterLab. Attach a network volume at `/workspace` to keep renders and `.blend` files: without one, `/workspace` is lost when the Pod restarts or stops.

Blender runs on a virtual display (Xvfb), because the add-on does not work in `blender -b`. If a script crashes Blender, it restarts within seconds. `/health` on port 8000 returns 200 once Blender answers, 503 while it starts. Logs are in `/var/log/blender/`.

The first Cycles render with OptiX on a new Pod takes a few minutes, because Blender builds its GPU kernels first. Until it finishes, Blender answers nothing else, so MCP calls and `/health` wait or time out. Renders after that start at once. The kernels are not kept when the Pod restarts.

### Use it as a Serverless worker

On a Serverless endpoint the image starts the render handler instead. Elsewhere, set `BLENDER_MODE=serverless`. Each job renders in a fresh `blender -b` process:

```json
{"input": {"script": "import bpy\nbpy.ops.mesh.primitive_monkey_add()",
           "engine": "CYCLES", "samples": 128, "resolution": [1920, 1080], "frames": [1]}}
```

- `script`: Python to run in Blender before rendering (`bpy` is imported).
- `blend_url` or `blend_base64`: a `.blend` file to open first.
- `engine`: `CYCLES` or `BLENDER_EEVEE` (default: the `.blend`'s engine, else `CYCLES`). `format`: `PNG` (default), `JPEG` or `OPEN_EXR`.
- `samples`, `resolution`, `frames`: override the scene's settings.

A new worker's first Cycles job with OptiX takes a few minutes longer, while Blender builds its GPU kernels.

A job needs `script`, `blend_url` or `blend_base64`. The response has `images`, one per frame, with `data` base64-encoded. Responses have a size limit, so for large or many frames set `BUCKET_ENDPOINT_URL`, `BUCKET_ACCESS_KEY_ID` and `BUCKET_SECRET_ACCESS_KEY`, and `data` becomes a bucket URL. These URLs are presigned and expire after 7 days.

Anyone who can submit jobs can run any Python in the worker, so keep the endpoint's API key secret.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `BLENDER_MCP_TOKEN` | (none) | Required for the MCP endpoint, 16+ characters. |
| `BLENDER_MCP_PORT` | `8000` | Port of the MCP endpoint. |
| `BLENDER_MCP_POLYHAVEN` | `1` | `0` turns Poly Haven assets off. |
| `BLENDER_CYCLES_DEVICE` | auto | `OPTIX`, `CUDA` or `CPU`. |
| `BLENDER_MODE` | auto | `pod` or `serverless`. |
| `BLENDER_JOB_TIMEOUT` | `3600` | Serverless: seconds per job. |
| `BLENDER_MAX_BLEND_MB` | `2048` | Serverless: largest `blend_url` download. |

### Available configurations

- **Blender**: 5.3.1
- **GPU**: NVIDIA with graphics support (not MIG slices)
- **Ubuntu**: 24.04 (Noble)

### Links

- [Blender manual](https://docs.blender.org/manual/en/latest/) and [Python API](https://docs.blender.org/api/current/)
- [Blender MCP](https://github.com/ahujasid/blender-mcp)

Please also see [../base/README.md](../base/README.md)

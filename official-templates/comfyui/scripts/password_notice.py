"""Show setup instructions on the port of a service that has no password."""

import argparse

from aiohttp import web


SERVICES = {
    "ComfyUI": ("COMFYUI_PASSWORD", 8188, "This prevents someone with your pod URL from running workflows on your GPU."),
    "FileBrowser": ("FILEBROWSER_PASSWORD", 8080, "This prevents someone with your pod URL from opening or changing your workspace files."),
}


def create_app(service, minimum):
    variable, _, reason = SERVICES[service]
    unit = "character" if minimum == 1 else "characters"
    requirement = (
        f"Use at least <strong>{minimum} {unit}</strong>, including at least one non-whitespace character."
        if minimum else
        "The template's password minimum is invalid. Ask the template owner to set a positive whole number."
    )
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Set your {service} password</title>
<style>
body {{ font: 1rem/1.6 system-ui, sans-serif; color: #20232a; margin: 0; }}
main {{ max-width: 36rem; margin: 12vh auto; padding: 0 1.5rem; }}
h1 {{ line-height: 1.2; }}
code {{ background: #f1f2f4; padding: .15em .35em; overflow-wrap: anywhere; }}
li {{ margin: .45em 0; }}
</style>
</head>
<body><main>
<h1>Set your {service} password</h1>
<p>For your security, set a password before you open {service}. {reason}</p>
<p>{requirement}</p>
<ol>
<li>Open <a href="https://console.runpod.io/pods">Pods in the Runpod console</a>.</li>
<li>Select this pod and choose <strong>Edit Pod</strong>.</li>
<li>Under <strong>Environment Variables</strong>, set <code>{variable}</code> to your password.</li>
<li>Save the changes. Once the pod restarts, refresh this page.</li>
</ol>
</main></body></html>"""

    async def notice(request):
        if request.path != "/" and "text/html" not in request.headers.get("Accept", ""):
            raise web.HTTPNotFound()
        return web.Response(text=page, content_type="text/html", headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
        })

    app = web.Application()
    app.router.add_get("/{path:.*}", notice)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=SERVICES)
    parser.add_argument("minimum", type=int)
    args = parser.parse_args()
    web.run_app(create_app(args.service, args.minimum), host="0.0.0.0", port=SERVICES[args.service][1], access_log=None, print=None)

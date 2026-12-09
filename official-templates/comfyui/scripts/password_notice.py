"""Show setup instructions on the port of a service that has no password."""

import argparse

from aiohttp import web


SERVICES = {
    "ComfyUI": ("COMFYUI_PASSWORD", 8188),
    "FileBrowser": ("FILEBROWSER_PASSWORD", 8080),
}


def create_app(service):
    variable, _ = SERVICES[service]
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
<p>{service} is off because <code>{variable}</code> is missing or blank.</p>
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
    service = parser.parse_args().service
    web.run_app(create_app(service), host="0.0.0.0", port=SERVICES[service][1], access_log=None, print=None)

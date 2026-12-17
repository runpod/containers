"""Run by start.sh in the Pod's Blender: `blender --python` this.

Enables the MCP add-on the way ticking it in Preferences does. `--addons` only
registers it: Blender then keeps no preferences for it, and every setting the
add-on reads falls back to its default, with nothing a script can change.

Then turns Poly Haven on. The add-on keeps asset sources off until someone
ticks them in its sidebar, which a Pod's Blender has no window for. Poly Haven
needs no account or key (its assets are CC0); BLENDER_MCP_POLYHAVEN=0 leaves
it off. Sources that need a key stay off.
"""

import os
import sys

import addon_utils
import bpy

ADDON = "blender_mcp"

addon_utils.enable(ADDON, default_set=True, persistent=True)
addon = bpy.context.preferences.addons.get(ADDON)
if addon is None:
    sys.exit(f"runpod: the {ADDON} add-on did not load")
addon.preferences.use_polyhaven = os.environ.get("BLENDER_MCP_POLYHAVEN", "1") != "0"
print("runpod: Poly Haven assets", "on" if addon.preferences.use_polyhaven else "off", flush=True)

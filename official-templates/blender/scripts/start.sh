#!/bin/bash
# Entry point of runpod/blender.
#
# Serverless worker (RUNPOD_WEBHOOK_GET_JOB is set, which is how the runpod SDK
# itself tells a worker from a local run), or BLENDER_MODE=serverless: run the
# render handler and nothing else.
#
# Pod: start Blender with its MCP add-on on a virtual display, and the MCP
# endpoint in front of it, then hand over to runpod/base's /start.sh for nginx,
# SSH and JupyterLab. Blender runs with its UI because the add-on refuses to
# run in `blender -b`, where it would never get to execute a command. Nothing
# is drawn to a screen: the display is Xvfb and the GPU does the rendering.
set -euo pipefail

BLENDER_HOME=/opt/runpod/blender
VENV_PYTHON=${BLENDER_HOME}/venv/bin/python
BLENDER_BIN=/usr/local/bin/blender
BASE_START=/start.sh
LOG_DIR=/var/log/blender
X11_TMP=/tmp
DISPLAY_NUM=99
MESA_EGL_VENDOR=/usr/share/glvnd/egl_vendor.d/50_mesa.json
# Same floor as runpod_blender_auth.MIN_TOKEN_LENGTH.
MIN_TOKEN_LENGTH=16
# A program that keeps failing at start is retried ever more slowly, and its log
# is moved aside once it is this big, so a crash loop cannot fill the disk.
RESTART_MIN_DELAY=5
RESTART_MAX_DELAY=60
# A run at least this long was a real start: the next restart is quick again.
RESTART_RESET_SECONDS=60
LOG_MAX_BYTES=10485760

mode=${BLENDER_MODE:-}
if [[ -z $mode ]]; then
    if [[ -n ${RUNPOD_WEBHOOK_GET_JOB:-} ]]; then mode=serverless; else mode=pod; fi
fi

case $mode in
    serverless)
        cd "$BLENDER_HOME"
        exec "$VENV_PYTHON" -u "$BLENDER_HOME/handler.py" "$@"
        ;;
    pod) ;;
    *)
        echo "BLENDER_MODE must be pod or serverless, got '$mode'" >&2
        exit 1
        ;;
esac

# Runs a command in the background for as long as the Pod runs, restarting it
# when it exits: a script sent over MCP can crash Blender, and the next request
# should find a fresh one rather than nothing.
keep_running() {
    local name=$1
    shift
    local log="${LOG_DIR}/${name}.log"
    (
        delay=$RESTART_MIN_DELAY
        while true; do
            if [[ -f $log && $(wc -c <"$log") -gt $LOG_MAX_BYTES ]]; then
                mv -f "$log" "${log}.1"
            fi
            started=$SECONDS
            "$@" >>"$log" 2>&1 || true
            if ((SECONDS - started >= RESTART_RESET_SECONDS)); then
                delay=$RESTART_MIN_DELAY
            fi
            echo "$(date -u +%FT%TZ) ${name} exited, restarting in ${delay}s" >>"$log"
            sleep "$delay"
            delay=$((delay * 2 > RESTART_MAX_DELAY ? RESTART_MAX_DELAY : delay * 2))
        done
    ) &
}

# A killed Xvfb leaves its lock and socket behind, and the next one refuses to
# start on a display it thinks is taken, so clear them before every start.
# Xvfb gets Mesa's EGL only: on GPUs without a display engine (A100, H100, B200)
# NVIDIA's EGL, which the `graphics` capability mounts, segfaults in Xvfb's GLX
# setup, and Xvfb renders in software anyway. Blender keeps NVIDIA's.
start_xvfb() {
    rm -f "${X11_TMP}/.X${DISPLAY_NUM}-lock" "${X11_TMP}/.X11-unix/X${DISPLAY_NUM}"
    __EGL_VENDOR_LIBRARY_FILENAMES="$MESA_EGL_VENDOR" \
        Xvfb ":${DISPLAY_NUM}" -screen 0 1920x1080x24 -nolisten tcp
}

mkdir -p "$LOG_DIR"
# Blender tries Wayland before X11, and without a runtime dir libwayland prints
# an error and a backtrace on every start that reads like a crash.
XDG_RUNTIME_DIR="${X11_TMP}/runtime-${EUID}"
export XDG_RUNTIME_DIR
mkdir -p "$XDG_RUNTIME_DIR"
chmod 0700 "$XDG_RUNTIME_DIR"

keep_running xvfb start_xvfb
export DISPLAY=":${DISPLAY_NUM}"
keep_running blender "$BLENDER_BIN" --python "$BLENDER_HOME/runpod_blender_addon.py"

port=${BLENDER_MCP_PORT:-8000}
token=${BLENDER_MCP_TOKEN:-}
if [[ ${#token} -ge $MIN_TOKEN_LENGTH ]]; then
    keep_running mcp env PYTHONPATH="$BLENDER_HOME" "$VENV_PYTHON" "$BLENDER_HOME/runpod_blender_mcp.py"
    echo "Blender MCP endpoint: https://${RUNPOD_POD_ID:-<pod-id>}-${port}.proxy.runpod.net/mcp"
    echo "  (header: Authorization: Bearer <BLENDER_MCP_TOKEN>; logs in ${LOG_DIR})"
else
    if [[ -n $token ]]; then
        echo "BLENDER_MCP_TOKEN is shorter than ${MIN_TOKEN_LENGTH} characters; the Blender MCP"
    else
        echo "BLENDER_MCP_TOKEN is not set; the Blender MCP"
    fi
    echo "endpoint on :${port} was not started. It runs Python in Blender for whoever"
    echo "calls it, so it needs a token of at least ${MIN_TOKEN_LENGTH} characters. Set"
    echo "BLENDER_MCP_TOKEN to a long random secret and restart the Pod. Blender itself"
    echo "is running; logs in ${LOG_DIR}."
fi

exec "$BASE_START" "$@"

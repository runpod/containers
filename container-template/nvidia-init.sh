#!/bin/sh
# Runpod images set their own ENTRYPOINT (tini), and in Docker that replaces the
# one the parent image ships rather than adding to it. The CUDA and NGC parents
# ship /opt/nvidia/nvidia_entrypoint.sh, which prints the driver, SM, shm and
# version diagnostics people read in the pod log, so keep it in the chain when
# the parent has one. It ends in `exec "$@"` and changes nothing else. Parents
# without it (plain Ubuntu, ROCm) fall through.
set -eu

# Match the parent entrypoint's own behaviour for an empty command.
if [ "$#" -eq 0 ]; then
    set -- /bin/bash
fi

if [ -x /opt/nvidia/nvidia_entrypoint.sh ]; then
    exec /opt/nvidia/nvidia_entrypoint.sh "$@"
fi

exec "$@"

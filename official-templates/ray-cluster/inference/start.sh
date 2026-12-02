#!/usr/bin/env bash
# CMD of the ray-cluster inference variant, run on every node after the
# entrypoint (/opt/runpod/ray/entrypoint) has started Ray.
#
#   - Worker: nothing beyond Ray; vLLM runs from the head.
#   - Head: download the model, wait until NUM_NODES nodes have joined Ray,
#     then `vllm serve $MODEL_REPO` across the whole cluster: tensor
#     parallelism is the GPUs per node, pipeline parallelism the node count.
#     vLLM listens on 127.0.0.1:8000 only; the API on 4000 (LiteLLM's
#     default) is LiteLLM's proxy in front of it, which checks the key.
#   - No NODE_RANK (a plain pod): the same on this pod's GPUs, without Ray.
#
# Every path ends in /start.sh (SSH, Jupyter on the head, the dashboard front
# door, monitoring), and the download, the wait for the nodes, vLLM and
# LiteLLM run beside it, so the pod is up for interactive use meanwhile and
# stays up when they are not started or exit.
#
# Never `set -x` here: the API key is in the environment.
set -uo pipefail

readonly INFERENCE_DIR=/opt/runpod/inference
readonly LITELLM=/opt/litellm/bin/litellm
readonly LITELLM_DIR=/etc/litellm
readonly VLLM_PORT=8000
readonly API_PORT=4000
readonly MIN_KEY_LENGTH=16

log() { echo "[ray-inference] $*"; }
services() { exec /start.sh; }

# Written again below once the settings are accepted; post_start.sh scrapes
# LiteLLM only when it's there, so none may be left from an earlier boot.
rm -f "$LITELLM_DIR/master_key"

if [[ -n "${NODE_RANK:-}" && "$NODE_RANK" != 0 ]]; then
    log "worker node: Ray only; vLLM runs from the head"
    services
fi

# Not set is a choice (an interactive pod), not a failure, so it's worded like
# start.sh's "JUPYTER_PASSWORD is not set; skipping JupyterLab".
if [[ -z "${MODEL_REPO:-}" ]]; then
    log "MODEL_REPO is not set; skipping vLLM. To serve a model, set it to a Hugging Face model, such as Qwen/Qwen3-235B-A22B, and restart the pod. The pod stays up for interactive use."
    services
fi
# vllm serve would read a leading dash as an option, not the model.
if [[ "$MODEL_REPO" == -* ]]; then
    log "error: MODEL_REPO '$MODEL_REPO' starts with '-', so it is not a model, and vLLM was not started"
    services
fi

# --- Authentication --------------------------------------------------------- #
# LiteLLM's master key is LITELLM_MASTER_KEY (LiteLLM's own variable), and
# nothing else: it goes to API clients, so it must not be a secret that also
# opens the rest of the pod. It used to fall back to JUPYTER_PASSWORD, which is
# also the Ray token by default, so the API key ran jobs as root on every node
# and opened Jupyter and Grafana (STO-1388). Without it nothing is started; a
# key equal to the Ray token or to a password on this pod is refused too, and
# so is one shorter than MIN_KEY_LENGTH. Pasted whitespace around it is
# trimmed. The not-set error doesn't mention none on purpose: it would be the
# quickest way to a working pod, and it serves the API to anyone. LiteLLM checks it on every route but
# its health checks, /metrics included; vLLM behind it takes no key, being
# reachable only from this pod. Once every setting is accepted, the key also
# goes, root-only, to $LITELLM_DIR/master_key, which the head's Prometheus
# sends when it scrapes LiteLLM (post_start.sh).
key=${LITELLM_MASTER_KEY:-}
key="${key#"${key%%[![:space:]]*}"}"
key="${key%"${key##*[![:space:]]}"}"
if [[ -z "$key" ]]; then
    log "error: LITELLM_MASTER_KEY is not set, so vLLM was not started. Set it to a new random key for API clients (not JUPYTER_PASSWORD or the Ray token), such as the output of openssl rand -hex 32, and restart the pod."
    services
fi
if [[ "${key,,}" != none ]]; then
    ray_token=${RAY_AUTH_TOKEN:-}
    [[ -z "$ray_token" && -s "${RAY_AUTH_TOKEN_PATH:-}" ]] && ray_token=$(< "$RAY_AUTH_TOKEN_PATH")
    for name in ray_token JUPYTER_PASSWORD RAY_DASHBOARD_PASSWORD GRAFANA_PASSWORD; do
        secret=${!name:-}
        secret="${secret#"${secret%%[![:space:]]*}"}"
        secret="${secret%"${secret##*[![:space:]]}"}"
        if [[ -n "$secret" && "$key" == "$secret" ]]; then
            [[ "$name" == ray_token ]] && name="the Ray token"
            log "error: LITELLM_MASTER_KEY is the same as $name, so anyone with the API key could also run code on the cluster or sign in to the pod. vLLM was not started. Set LITELLM_MASTER_KEY to a different random key and restart the pod."
            services
        fi
    done
    unset ray_token secret
    if ((${#key} < MIN_KEY_LENGTH)); then
        log "error: LITELLM_MASTER_KEY is shorter than $MIN_KEY_LENGTH characters, so vLLM was not started. Set it to a longer random key, such as the output of openssl rand -hex 32, and restart the pod."
        services
    fi
fi
mkdir -p "$LITELLM_DIR" && chmod 700 "$LITELLM_DIR"
litellm_env=(DISABLE_ADMIN_UI=True LITELLM_LOCAL_MODEL_COST_MAP=True)
if [[ "${key,,}" == none ]]; then
    unset LITELLM_MASTER_KEY
    key=none
    # LiteLLM refuses to start without a master key unless told to.
    litellm_env+=(LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY=true)
    log "warn: LITELLM_MASTER_KEY=none: the API on $API_PORT answers every request without authentication"
else
    export LITELLM_MASTER_KEY=$key
    log "authentication on (key from LITELLM_MASTER_KEY): every route on $API_PORT except LiteLLM's health checks needs 'Authorization: Bearer <key>'"
fi
# vLLM reads VLLM_API_KEY itself, and LiteLLM sends it none.
unset VLLM_API_KEY

# --- vLLM arguments ----------------------------------------------------------- #
# Checked before anything starts, so a bad setting is reported at once.
model_args=()
[[ -n "${MAX_MODEL_LENGTH:-}" ]] && model_args+=(--max-model-len "$MAX_MODEL_LENGTH")

# Split like a shell command line, so a quoted argument (a JSON config with
# spaces, say) stays one argument; nothing in it is expanded or run.
mapfile -d '' -t extra_args < <(python3 -c '
import shlex, sys
try:
    args = shlex.split(sys.argv[1])
except ValueError as e:
    sys.exit(f"[ray-inference] VLLM_EXTRA_ARGS: {e}")
sys.stdout.write("".join(a + "\0" for a in args))
' "${VLLM_EXTRA_ARGS:-}")
if ! wait $!; then
    log "error: VLLM_EXTRA_ARGS can't be split into arguments (see above), so vLLM was not started"
    services
fi
# The download before vLLM fetches the revision, into the directory and in
# the load format vLLM will read, and LiteLLM asks vLLM for the model by the
# first --served-model-name, its name in vLLM's responses; the last one given
# wins, as in vLLM.
revision='' download_dir='' load_format=auto served_name=''
for ((i = 0; i < ${#extra_args[@]}; i++)); do
    arg=${extra_args[i]}
    # vLLM takes --api_key as --api-key, and (argparse's allow_abbrev) any
    # unambiguous prefix, such as --api-k; an ambiguous one fails vLLM anyway.
    opt=${arg%%=*}
    opt=${opt//_/-}
    [[ "$arg" == *=* ]] && value=${arg#*=} || value=${extra_args[i + 1]:-}
    for name in --api-key --config --revision --download-dir --load-format --served-model-name; do
        if [[ "$opt" == --?* && "$name" == "$opt"* ]]; then
            opt=$name
            break
        fi
    done
    case "$opt" in
        --api-key)
            log "error: VLLM_EXTRA_ARGS sets --api-key, which LiteLLM can't send, and vLLM would print it to the pod logs at startup. Remove it (LiteLLM checks LITELLM_MASTER_KEY on $API_PORT) and restart the pod. vLLM was not started."
            services
            ;;
        --config)
            log "error: VLLM_EXTRA_ARGS sets --config, whose file can set options this script must see (--api-key, --served-model-name, --revision, --download-dir, --load-format). Put its options in VLLM_EXTRA_ARGS instead and restart the pod. vLLM was not started."
            services
            ;;
        --revision) revision=$value ;;
        --download-dir) download_dir=$value ;;
        --load-format) load_format=$value ;;
        --served-model-name) served_name=$value ;;
        *) ;;
    esac
done

# --- Shape -------------------------------------------------------------------- #
# On a cluster, the GPUs per node are known once every node has joined Ray,
# which the background job below waits for.
parallel_args=()
if [[ -n "${NODE_RANK:-}" ]]; then
    nodes=${NUM_NODES:-1}
    if ! [[ "$nodes" =~ ^[0-9]{1,4}$ ]] || ((10#$nodes < 1)); then
        log "error: NUM_NODES '$nodes' is not a node count, so vLLM was not started"
        services
    fi
    nodes=$((10#$nodes))
    parallel_args=(--distributed-executor-backend ray --pipeline-parallel-size "$nodes")
else
    gpus=$(nvidia-smi -L 2> /dev/null | grep -c '^GPU ') || gpus=0
    if ((gpus == 0)); then
        log "error: no GPU visible, so vLLM was not started"
        services
    fi
fi

(
    umask 077
    printf '%s' "$key" > "$LITELLM_DIR/master_key"
)

# --- vLLM --------------------------------------------------------------------- #
# In the background, so SSH and Jupyter come up meanwhile: download the model
# (download_model.py says why the head does it first; a local directory is
# served as is), wait for the nodes, which join during the download, then
# serve. A refusal here ends the job: /start.sh is already running.
(
    if [[ ! -d "$MODEL_REPO" ]]; then
        log "downloading $MODEL_REPO into ${download_dir:-the Hugging Face cache (${HF_HOME:-~/.cache/huggingface})} before starting vLLM"
        if ! env -u LITELLM_MASTER_KEY python3 "$INFERENCE_DIR/download_model.py" \
            "$MODEL_REPO" "$revision" "$download_dir" "$load_format"; then
            log "error: could not download $MODEL_REPO (see above), so vLLM was not started. Check MODEL_REPO, HF_TOKEN for a gated or private model, and the free space there, then restart the pod."
            exit 1
        fi
    fi
    if [[ -n "${NODE_RANK:-}" ]]; then
        gpus=$(python3 "$INFERENCE_DIR/wait_for_nodes.py" "$nodes")
        case $? in
            0) ;;
            2)
                log "error: the cluster can't be split into $nodes pipeline stages, so vLLM was not started"
                exit 1
                ;;
            *)
                log "error: could not read the cluster's nodes from Ray (see above and /tmp/ray/session_latest/logs), so vLLM was not started"
                exit 1
                ;;
        esac
    fi
    # VLLM_EXTRA_ARGS follows the derived settings so it can override them;
    # the listen address is last, so vLLM stays reachable only from this pod.
    cmd=(vllm serve "$MODEL_REPO" "${parallel_args[@]}" --tensor-parallel-size "$gpus"
        "${model_args[@]}" "${extra_args[@]}" --host 127.0.0.1 --port "$VLLM_PORT")
    log "starting vLLM on 127.0.0.1:$VLLM_PORT: ${cmd[*]}"
    env -u LITELLM_MASTER_KEY "${cmd[@]}"
    log "vLLM exited with status $?; the pod stays up. Restart the pod to serve again."
) &
vllm_job=$!

# --- LiteLLM ------------------------------------------------------------------ #
# One model, under vLLM's name for it (MODEL_REPO, or a --served-model-name),
# so clients use the same model id as with vLLM directly. Written as JSON
# (valid YAML), so no model name can break the config. LiteLLM starts only
# once vLLM answers /health, so while the model loads nothing listens on the
# API port (the Runpod proxy answers 502) instead of LiteLLM failing every
# request with a 500 and a logged traceback. If vLLM exits first, LiteLLM is
# not started. Prometheus metrics on /metrics.
# No admin UI (it needs a database this pod doesn't have) and no fetch of the
# model price map. Without a database, a key other than the master key gets
# LiteLLM's 400 "No connected db." rather than a 401: still refused. LiteLLM
# also refuses to start on a publicly known master key, such as sk-1234.
model_name=${served_name:-$MODEL_REPO}
if ! python3 - "$model_name" "$VLLM_PORT" > "$LITELLM_DIR/config.json" << 'EOF'
import json, sys

model, vllm_port = sys.argv[1:]
print(json.dumps({
    "model_list": [{
        "model_name": model,
        "litellm_params": {
            "model": f"hosted_vllm/{model}",
            "api_base": f"http://127.0.0.1:{vllm_port}/v1",
            "api_key": "unused",
        },
    }],
    "litellm_settings": {
        "callbacks": ["prometheus"],
        # A rejected key is recorded as-is in this label, so a mistyped key
        # would sit in plain text in Prometheus and Grafana.
        "prometheus_exclude_labels": ["hashed_api_key"],
    },
}, indent=2))
EOF
then
    log "error: could not write $LITELLM_DIR/config.json (see above), so LiteLLM was not started"
    services
fi
log "LiteLLM will start on $API_PORT for $model_name once vLLM has loaded the model"
(
    until curl -sf --max-time 5 -o /dev/null "http://127.0.0.1:$VLLM_PORT/health"; do
        if ! kill -0 "$vllm_job" 2> /dev/null; then
            log "vLLM exited before it was ready, so LiteLLM was not started"
            exit 0
        fi
        sleep 5
    done
    log "vLLM is ready; starting LiteLLM on $API_PORT"
    env "${litellm_env[@]}" "$LITELLM" --config "$LITELLM_DIR/config.json" --host 0.0.0.0 --port "$API_PORT"
    log "LiteLLM exited with status $?; the pod stays up. Restart the pod to serve again."
) &

services

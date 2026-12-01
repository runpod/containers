# shellcheck shell=bash
# Sourced by composite actions. A failed job can only be re-run after the
# whole workflow run finishes, so transient registry/mirror errors are
# retried inside the step instead.

_retry_args_ok() {
  if ! [[ "$1" =~ ^[1-9][0-9]*$ && "$2" =~ ^[0-9]+$ ]]; then
    echo "::error::retry: invalid attempts='$1' or delay='$2'" >&2
    return 2
  fi
}

# retry <attempts> <base-delay-seconds> <label> <command...>
#   Runs <command> up to <attempts> times, sleeping attempt*<base-delay>
#   between tries. Retry notices go to stderr so callers can capture stdout.
retry() {
  local max_attempts="$1" base_delay="$2" label="$3"
  shift 3
  _retry_args_ok "${max_attempts}" "${base_delay}" || return 2
  local attempt
  for attempt in $(seq 1 "${max_attempts}"); do
    "$@" && return 0
    if [ "${attempt}" -lt "${max_attempts}" ]; then
      echo "::warning::${label} failed (attempt ${attempt}/${max_attempts}), retrying in $((attempt * base_delay))s" >&2
      sleep $((attempt * base_delay))
    fi
  done
  echo "::error::${label} failed after ${max_attempts} attempts" >&2
  return 1
}

# retry_if <attempts> <base-delay-seconds> <label> <ere> <command...>
#   Like retry, but a failure is only retried when the last lines of the
#   command's output (stdout+stderr) match the extended regex <ere>. Any other
#   failure returns at once, so a deterministic error is not paid for twice.
#   Only the tail is matched: tools such as buildx end with a summary of the
#   step that broke, while earlier output can mention errors that were
#   recovered from.
retry_if() {
  local max_attempts="$1" base_delay="$2" label="$3" pattern="$4"
  shift 4
  _retry_args_ok "${max_attempts}" "${base_delay}" || return 2
  local - attempt log cause
  set -o pipefail
  log="$(mktemp)"
  for attempt in $(seq 1 "${max_attempts}"); do
    if "$@" 2>&1 | tee "${log}"; then
      rm -f "${log}"
      return 0
    fi
    cause="$(tail -n 80 "${log}" | grep -Eo -m1 -- "${pattern}" || true)"
    if [ -z "${cause}" ]; then
      echo "::error::${label} failed with an error that is not a known transient one; not retrying" >&2
      rm -f "${log}"
      return 1
    fi
    if [ "${attempt}" -lt "${max_attempts}" ]; then
      echo "::warning::${label} failed on a transient error (${cause}), attempt ${attempt}/${max_attempts}, retrying in $((attempt * base_delay))s" >&2
      sleep $((attempt * base_delay))
    fi
  done
  rm -f "${log}"
  echo "::error::${label} failed after ${max_attempts} attempts" >&2
  return 1
}

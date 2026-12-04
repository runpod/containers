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
#   between tries. Each attempt's stdout is buffered: only the attempt that
#   succeeds reaches stdout, so `x=$(retry ...)` never mixes in a partial
#   answer from an attempt that died mid-stream. Failed attempts' stdout and
#   all retry notices go to stderr, into the log.
retry() {
  local max_attempts="$1" base_delay="$2" label="$3"
  shift 3
  _retry_args_ok "${max_attempts}" "${base_delay}" || return 2
  local attempt out
  out="$(mktemp)"
  for attempt in $(seq 1 "${max_attempts}"); do
    if "$@" > "${out}"; then
      cat "${out}"
      rm -f "${out}"
      return 0
    fi
    cat "${out}" >&2
    if [ "${attempt}" -lt "${max_attempts}" ]; then
      echo "::warning::${label} failed (attempt ${attempt}/${max_attempts}), retrying in $((attempt * base_delay))s" >&2
      sleep $((attempt * base_delay))
    fi
  done
  rm -f "${out}"
  echo "::error::${label} failed after ${max_attempts} attempts" >&2
  return 1
}

# retry_if <attempts> <base-delay-seconds> <label> <ere> <command...>
#   Like retry, but a failure is only retried when the command's output
#   (stdout+stderr) matches the extended regex <ere>, so a deterministic
#   error is not paid for twice. The match starts at buildx's own first error
#   line (`#12 ERROR: ...` or `ERROR: ...`): from there on it prints the
#   failing step's last lines and its final `failed to solve`, while a
#   parallel bake keeps printing the other targets, so a fixed tail window can
#   miss the cause. A step's own output carries a timestamp (`#12 3.4 ERROR:`),
#   so pip noise from a step that succeeded does not move the start. No such
#   line (a killed or hung build) means the whole output is matched.
#   Output streams as it runs, for long builds; do not capture it with $(...).
retry_if() {
  local max_attempts="$1" base_delay="$2" label="$3" pattern="$4"
  shift 4
  _retry_args_ok "${max_attempts}" "${base_delay}" || return 2
  local - attempt log cause
  set -o pipefail
  log="$(mktemp)"
  for attempt in $(seq 1 "${max_attempts}"); do
    # tee truncates the log, so each attempt is matched on its own output.
    if "$@" 2>&1 | tee "${log}"; then
      rm -f "${log}"
      return 0
    fi
    if grep -Eq '^(#[0-9]+ )?ERROR: ' "${log}"; then
      cause="$(sed -nE '/^(#[0-9]+ )?ERROR: /,$p' "${log}" | grep -Eo -m1 -- "${pattern}" || true)"
    else
      cause="$(grep -Eo -m1 -- "${pattern}" "${log}" || true)"
    fi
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

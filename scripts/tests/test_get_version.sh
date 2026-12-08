#!/usr/bin/env bash

set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
SCRIPT_PATH="${SCRIPT_PATH:-$REPO_ROOT/scripts/get_version.sh}"

TMP_ROOT=$(mktemp -d)
cleanup() {
  rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

PASS_COUNT=0
FAIL_COUNT=0
CASE_SEQ=0

# Globals populated by run_case
LAST_RC=0
LAST_STDOUT=""
LAST_STDERR=""
LAST_OUTPUT_FILE=""
LAST_GH_LOG=""
LAST_DUMPER_LOG=""

run_case() {
  local server="global"
  local server_version=""
  local server_version_without_patch=""
  local has_without_patch="false"
  local current_file_content=""
  local has_current_file="false"
  local expected_client_version=""
  local force_update="false"
  local gh_mode="missing"
  local gh_error=""

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --server)
        server="$2"
        shift 2
        ;;
      --server-version)
        server_version="$2"
        shift 2
        ;;
      --server-version-without-patch)
        server_version_without_patch="$2"
        has_without_patch="true"
        shift 2
        ;;
      --current)
        current_file_content="$2"
        has_current_file="true"
        shift 2
        ;;
      --expected)
        expected_client_version="$2"
        shift 2
        ;;
      --force-update)
        force_update="$2"
        shift 2
        ;;
      --release-exists)
        gh_mode="exists"
        shift
        ;;
      --gh-error)
        gh_mode="error"
        gh_error="$2"
        shift 2
        ;;
      *)
        echo "Internal test error: unknown option $1" >&2
        exit 2
        ;;
    esac
  done

  if [[ "$has_without_patch" != "true" ]]; then
    server_version_without_patch="${server_version%%-*}"
  fi

  CASE_SEQ=$((CASE_SEQ + 1))
  local case_dir="$TMP_ROOT/case_$CASE_SEQ"
  local bin_dir="$case_dir/bin"
  local work_dir="$case_dir/work"
  mkdir -p "$bin_dir" "$work_dir"

  if [[ "$has_current_file" == "true" ]]; then
    printf '%s' "$current_file_content" > "$work_dir/$server.txt"
  fi

  printf '%s' "$server_version" > "$case_dir/stub_version"
  printf '%s' "$server_version_without_patch" > "$case_dir/stub_version_without_patch"
  printf '%s' "$gh_mode" > "$case_dir/stub_gh_mode"
  printf '%s' "$gh_error" > "$case_dir/stub_gh_err"

  cat > "$bin_dir/assets-dumper" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$RUNNER_TEMP/dumper_calls.log"
for arg in "$@"; do
  if [[ "$arg" == "--without-patch" ]]; then
    cat "$RUNNER_TEMP/stub_version_without_patch"
    printf '\n'
    exit 0
  fi
done
cat "$RUNNER_TEMP/stub_version"
printf '\n'
EOF
  chmod +x "$bin_dir/assets-dumper"

  cat > "$bin_dir/gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$RUNNER_TEMP/gh_calls.log"
mode=$(cat "$RUNNER_TEMP/stub_gh_mode")
case "$mode" in
  exists)
    printf '{"tagName":"stub"}\n'
    exit 0
    ;;
  error)
    cat "$RUNNER_TEMP/stub_gh_err" >&2
    printf '\n' >&2
    exit 1
    ;;
  *)
    printf 'release not found\n' >&2
    exit 1
    ;;
esac
EOF
  chmod +x "$bin_dir/gh"

  LAST_OUTPUT_FILE="$case_dir/github_output.txt"
  LAST_GH_LOG="$case_dir/gh_calls.log"
  LAST_DUMPER_LOG="$case_dir/dumper_calls.log"
  : > "$LAST_OUTPUT_FILE"

  local stdout_file="$case_dir/stdout.txt"
  local stderr_file="$case_dir/stderr.txt"

  LAST_RC=0
  (
    cd "$work_dir" &&
    PATH="$bin_dir:$PATH" \
    RUNNER_TEMP="$case_dir" \
    GITHUB_OUTPUT="$LAST_OUTPUT_FILE" \
    GITHUB_REPOSITORY="arisu-archive/bluearchive-data" \
    SERVER="$server" \
    FORCE_UPDATE="$force_update" \
    EXPECTED_CLIENT_VERSION="$expected_client_version" \
      bash "$SCRIPT_PATH"
  ) >"$stdout_file" 2>"$stderr_file" || LAST_RC=$?

  LAST_STDOUT=$(cat "$stdout_file")
  LAST_STDERR=$(cat "$stderr_file")
}

get_output() {
  local key="$1"
  local line
  local found=""
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == "${key}="* ]]; then
      found="${line#*=}"
    fi
  done < "$LAST_OUTPUT_FILE"
  printf '%s' "$found"
}

has_output() {
  local key="$1"
  local line
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == "${key}="* ]]; then
      return 0
    fi
  done < "$LAST_OUTPUT_FILE"
  return 1
}

gh_call_count() {
  if [[ ! -f "$LAST_GH_LOG" ]]; then
    printf '0'
    return
  fi
  wc -l < "$LAST_GH_LOG" | tr -d ' '
}

dumper_call_count() {
  if [[ ! -f "$LAST_DUMPER_LOG" ]]; then
    printf '0'
    return
  fi
  wc -l < "$LAST_DUMPER_LOG" | tr -d ' '
}

record_ok() {
  local name="$1"
  PASS_COUNT=$((PASS_COUNT + 1))
  printf 'ok - %s\n' "$name"
}

record_fail() {
  local name="$1"
  local reason="$2"
  FAIL_COUNT=$((FAIL_COUNT + 1))
  printf 'FAIL - %s: %s\n' "$name" "$reason"
  if [[ -n "$LAST_STDOUT" ]]; then
    printf '  stdout: %s\n' "$LAST_STDOUT"
  fi
  if [[ -n "$LAST_STDERR" ]]; then
    printf '  stderr: %s\n' "$LAST_STDERR"
  fi
}

# Case 1 (Oracle #1, fails on master): expected client version mismatch -> non-zero exit
test_expected_client_version_mismatch_exits_nonzero() {
  local name="expected_client_version_mismatch_exits_nonzero"
  run_case \
    --server global \
    --server-version "1.96.474931-1798" \
    --current "1.96.474931-1792" \
    --expected "1.96.484093" \
    --force-update false

  if [[ "$LAST_RC" -ne 1 ]]; then
    record_fail "$name" "expected exit 1, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$LAST_STDOUT" != *"::error title=Client Version Mismatch::"* ]]; then
    record_fail "$name" "expected Client Version Mismatch ::error in stdout"
  elif has_output "skip"; then
    record_fail "$name" "expected no skip output, got skip=$(get_output skip)"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

# Case 2 (Oracle #2, fails on master): new client version without expectation -> skip=true
test_new_client_version_without_expectation_skips_for_release_chain() {
  local name="new_client_version_without_expectation_skips_for_release_chain"
  run_case \
    --server global \
    --server-version "1.96.484093-1811" \
    --current "1.96.474931-1798" \
    --expected "" \
    --force-update false

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "true" ]]; then
    record_fail "$name" "expected skip=true, got '$(get_output skip)'"
  elif [[ "$(get_output version)" != "1.96.484093-1811" ]]; then
    record_fail "$name" "expected version=1.96.484093-1811, got '$(get_output version)'"
  elif [[ "$(get_output version_without_patch)" != "1.96.484093" ]]; then
    record_fail "$name" "expected version_without_patch=1.96.484093, got '$(get_output version_without_patch)'"
  elif [[ "$LAST_STDOUT" != *"::notice::new client version 1.96.484093 is left to the release chain"* ]]; then
    record_fail "$name" "missing release-chain notice in stdout"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

# Case 3 (Oracle #3): same client part, new resource suffix, no release -> skip=false
test_same_client_new_resource_suffix_proceeds() {
  local name="same_client_new_resource_suffix_proceeds"
  run_case \
    --server global \
    --server-version "1.96.484093-1812" \
    --current "1.96.484093-1811" \
    --expected "" \
    --force-update false

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "false" ]]; then
    record_fail "$name" "expected skip=false, got '$(get_output skip)'"
  elif [[ "$(get_output version)" != "1.96.484093-1812" ]]; then
    record_fail "$name" "expected version=1.96.484093-1812, got '$(get_output version)'"
  elif [[ "$(get_output version_without_patch)" != "1.96.484093" ]]; then
    record_fail "$name" "expected version_without_patch=1.96.484093, got '$(get_output version_without_patch)'"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  elif ! grep -Fq "global-1.96.484093-1812" "$LAST_GH_LOG"; then
    record_fail "$name" "expected gh call for global-1.96.484093-1812"
  else
    record_ok "$name"
  fi
}

# Case 4 (Oracle #4): release exists (stub gh release view exit 0) -> skip=true
test_existing_release_skips() {
  local name="existing_release_skips"
  run_case \
    --server global \
    --server-version "1.96.484093-1811" \
    --current "1.96.474931-1798" \
    --expected "1.96.484093" \
    --force-update false \
    --release-exists

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "true" ]]; then
    record_fail "$name" "expected skip=true, got '$(get_output skip)'"
  elif [[ "$(get_output version)" != "1.96.484093-1811" ]]; then
    record_fail "$name" "expected version=1.96.484093-1811, got '$(get_output version)'"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  elif ! grep -Fq "global-1.96.484093-1811" "$LAST_GH_LOG"; then
    record_fail "$name" "expected gh call for global-1.96.484093-1811"
  else
    record_ok "$name"
  fi
}

# Case 5 (Oracle #5): server version "error code: 522" -> non-zero exit
test_invalid_error_522_body_exits_nonzero() {
  local name="invalid_error_522_body_exits_nonzero"
  run_case \
    --server global \
    --server-version "error code: 522" \
    --current "1.96.484093-1811"

  if [[ "$LAST_RC" -ne 1 ]]; then
    record_fail "$name" "expected exit 1, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 assets-dumper call, got $(dumper_call_count)"
  elif [[ "$LAST_STDOUT" != *"::error title=Invalid Resources Version::"* ]]; then
    record_fail "$name" "expected Invalid Resources Version ::error in stdout"
  elif has_output "skip"; then
    record_fail "$name" "expected no skip output"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

test_expected_client_version_mismatch_fails_even_with_force_update() {
  local name="expected_client_version_mismatch_fails_even_with_force_update"
  run_case \
    --server global \
    --server-version "1.96.474931-1798" \
    --current "1.96.474931-1792" \
    --expected "1.96.484093" \
    --force-update true

  if [[ "$LAST_RC" -ne 1 ]]; then
    record_fail "$name" "expected exit 1, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$LAST_STDOUT" != *"::error title=Client Version Mismatch::"* ]]; then
    record_fail "$name" "expected Client Version Mismatch ::error in stdout"
  elif has_output "skip"; then
    record_fail "$name" "expected no skip output"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

test_matching_expected_client_version_proceeds_when_release_missing() {
  local name="matching_expected_client_version_proceeds_when_release_missing"
  run_case \
    --server japan \
    --server-version "1.75.479435-r98_m81s8lujoe758v7hx7q3" \
    --current "1.74.471552-r97_smye2hsci0j2dhmvotor" \
    --expected "1.75.479435" \
    --force-update false

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "false" ]]; then
    record_fail "$name" "expected skip=false, got '$(get_output skip)'"
  elif [[ "$(get_output version)" != "1.75.479435-r98_m81s8lujoe758v7hx7q3" ]]; then
    record_fail "$name" "unexpected version '$(get_output version)'"
  elif [[ "$(get_output version_without_patch)" != "1.75.479435" ]]; then
    record_fail "$name" "unexpected version_without_patch '$(get_output version_without_patch)'"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  elif ! grep -Fq "japan-1.75.479435-r98_m81s8lujoe758v7hx7q3" "$LAST_GH_LOG"; then
    record_fail "$name" "expected gh call for japan-1.75.479435-r98_m81s8lujoe758v7hx7q3"
  else
    record_ok "$name"
  fi
}

test_force_update_overrides_client_change_and_existing_release() {
  local name="force_update_overrides_client_change_and_existing_release"
  run_case \
    --server global \
    --server-version "1.96.484093-1811" \
    --current "1.96.474931-1798" \
    --expected "" \
    --force-update true \
    --release-exists

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "false" ]]; then
    record_fail "$name" "expected skip=false, got '$(get_output skip)'"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

test_same_version_as_current_skips() {
  local name="same_version_as_current_skips"
  run_case \
    --server global \
    --server-version "1.96.484093-1811" \
    --current "1.96.484093-1811" \
    --expected "" \
    --force-update false

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "true" ]]; then
    record_fail "$name" "expected skip=true, got '$(get_output skip)'"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

test_gh_unexpected_error_fails_closed() {
  local name="gh_unexpected_error_fails_closed"
  run_case \
    --server global \
    --server-version "1.96.484093-1812" \
    --current "1.96.484093-1811" \
    --gh-error "HTTP 500: Internal Server Error"

  if [[ "$LAST_RC" -ne 1 ]]; then
    record_fail "$name" "expected exit 1, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  elif [[ "$LAST_STDOUT" != *"::error title=Release Check Failed::"* || "$LAST_STDOUT" != *"HTTP 500: Internal Server Error"* ]]; then
    record_fail "$name" "expected Release Check Failed ::error with HTTP 500 in stdout"
  elif has_output "skip"; then
    record_fail "$name" "expected no skip output"
  else
    record_ok "$name"
  fi
}

test_empty_version_with_expectation_exits_nonzero() {
  local name="empty_version_with_expectation_exits_nonzero"
  run_case \
    --server global \
    --server-version "" \
    --expected "1.96.484093"

  if [[ "$LAST_RC" -ne 1 ]]; then
    record_fail "$name" "expected exit 1, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 assets-dumper call, got $(dumper_call_count)"
  elif [[ "$LAST_STDOUT" != *"::error title=Client Version Mismatch::"* ]]; then
    record_fail "$name" "expected Client Version Mismatch ::error in stdout"
  elif has_output "skip"; then
    record_fail "$name" "expected no skip output"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

test_empty_version_without_expectation_skips() {
  local name="empty_version_without_expectation_skips"
  run_case \
    --server global \
    --server-version "" \
    --expected ""

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 assets-dumper call, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "true" ]]; then
    record_fail "$name" "expected skip=true, got '$(get_output skip)'"
  elif [[ "$(gh_call_count)" -ne 0 ]]; then
    record_fail "$name" "expected 0 gh calls, got $(gh_call_count)"
  else
    record_ok "$name"
  fi
}

test_client_part_uses_text_before_first_hyphen() {
  local name="client_part_uses_text_before_first_hyphen"
  run_case \
    --server japan \
    --server-version "1.75.479435-r98-hotfix" \
    --current "1.75.479435-r98_prev" \
    --expected "1.75.479435" \
    --force-update false

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "false" ]]; then
    record_fail "$name" "expected skip=false, got '$(get_output skip)'"
  elif [[ "$(get_output version)" != "1.75.479435-r98-hotfix" ]]; then
    record_fail "$name" "unexpected version '$(get_output version)'"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  elif ! grep -Fq "japan-1.75.479435-r98-hotfix" "$LAST_GH_LOG"; then
    record_fail "$name" "expected gh call for japan-1.75.479435-r98-hotfix"
  else
    record_ok "$name"
  fi
}

test_cron_existing_release_skips() {
  local name="cron_existing_release_skips"
  run_case \
    --server global \
    --server-version "1.96.484093-1812" \
    --current "1.96.484093-1811" \
    --expected "" \
    --force-update false \
    --release-exists

  if [[ "$LAST_RC" -ne 0 ]]; then
    record_fail "$name" "expected exit 0, got $LAST_RC"
  elif [[ "$(dumper_call_count)" -ne 2 ]]; then
    record_fail "$name" "expected 2 assets-dumper calls, got $(dumper_call_count)"
  elif [[ "$(get_output skip)" != "true" ]]; then
    record_fail "$name" "expected skip=true, got '$(get_output skip)'"
  elif [[ "$(get_output version)" != "1.96.484093-1812" ]]; then
    record_fail "$name" "unexpected version '$(get_output version)'"
  elif [[ "$(gh_call_count)" -ne 1 ]]; then
    record_fail "$name" "expected 1 gh call, got $(gh_call_count)"
  elif ! grep -Fq "global-1.96.484093-1812" "$LAST_GH_LOG"; then
    record_fail "$name" "expected gh call for global-1.96.484093-1812"
  else
    record_ok "$name"
  fi
}

EXPECTED_TESTS=14
test_expected_client_version_mismatch_exits_nonzero
test_new_client_version_without_expectation_skips_for_release_chain
test_same_client_new_resource_suffix_proceeds
test_existing_release_skips
test_invalid_error_522_body_exits_nonzero
test_expected_client_version_mismatch_fails_even_with_force_update
test_matching_expected_client_version_proceeds_when_release_missing
test_force_update_overrides_client_change_and_existing_release
test_same_version_as_current_skips
test_gh_unexpected_error_fails_closed
test_empty_version_with_expectation_exits_nonzero
test_empty_version_without_expectation_skips
test_client_part_uses_text_before_first_hyphen
test_cron_existing_release_skips

printf '\nSummary: %d passed, %d failed\n' "$PASS_COUNT" "$FAIL_COUNT"
if (( FAIL_COUNT > 0 || PASS_COUNT != EXPECTED_TESTS )); then
  exit 1
fi

#!/usr/bin/env bash

set -euo pipefail

FORCE_UPDATE="${FORCE_UPDATE:-false}"
EXPECTED_CLIENT_VERSION="${EXPECTED_CLIENT_VERSION:-}"

version=$("$RUNNER_TEMP/bin/assets-dumper" version -s "$SERVER")
if [[ -z "$version" ]]; then
  if [[ -n "$EXPECTED_CLIENT_VERSION" ]]; then
    echo "::error title=Client Version Mismatch::Expected client version $EXPECTED_CLIENT_VERSION, but assets-dumper returned empty version"
    exit 1
  fi
  echo "skip=true" >> "$GITHUB_OUTPUT"
  exit 0
fi
if [[ ! "$version" =~ ^[0-9]+(\.[0-9]+)+-[A-Za-z0-9._-]+$ ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid version"
  exit 1
fi

version_without_patch=$("$RUNNER_TEMP/bin/assets-dumper" version -s "$SERVER" --without-patch)
version_without_patch=${version_without_patch%-}
if [[ ! "$version_without_patch" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid version without patch"
  exit 1
fi

client_version=${version%%-*}
if [[ -n "$EXPECTED_CLIENT_VERSION" && "$client_version" != "$EXPECTED_CLIENT_VERSION" ]]; then
  echo "::error title=Client Version Mismatch::Expected client version $EXPECTED_CLIENT_VERSION, got $client_version (full version: $version)"
  exit 1
fi

current=
if [[ -f "$SERVER.txt" ]]; then
  current=$(<"$SERVER.txt")
fi
current_client=${current%%-*}

skip=false
if [[ -z "$EXPECTED_CLIENT_VERSION" && "$FORCE_UPDATE" != "true" && -n "$current" && "$client_version" != "$current_client" ]]; then
  skip=true
  echo "::notice::new client version $client_version is left to the release chain"
elif [[ "$FORCE_UPDATE" != "true" ]]; then
  release_tag="${SERVER}-${version}"
  gh_args=(release view "$release_tag" --json tagName)
  if [[ -n "${GITHUB_REPOSITORY:-}" ]]; then
    gh_args+=(--repo "$GITHUB_REPOSITORY")
  fi
  if gh_output=$(gh "${gh_args[@]}" 2>&1); then
    skip=true
    echo "::notice::release $release_tag already exists"
  elif [[ "$gh_output" != *"release not found"* && "$gh_output" != *"HTTP 404"* ]]; then
    echo "::error title=Release Check Failed::Failed to check release $release_tag: $gh_output"
    exit 1
  elif [[ "$current" == "$version" ]]; then
    skip=true
  fi
fi

{
  echo "version=$version"
  echo "version_without_patch=$version_without_patch"
  echo "skip=$skip"
} >> "$GITHUB_OUTPUT"
echo "::notice title=Latest Resources Version::$version"

#!/usr/bin/env bash

set -euo pipefail

version=$("$RUNNER_TEMP/bin/assets-dumper" version -s "$SERVER")
if [[ -z "$version" && -z "${EXPECTED_CLIENT_VERSION:-}" ]]; then
  echo "skip=true" >> "$GITHUB_OUTPUT"
  exit 0
fi
if [[ -n "${EXPECTED_CLIENT_VERSION:-}" && "$version" != "${EXPECTED_CLIENT_VERSION}-"* ]]; then
  echo "::error title=Unexpected Client Version::Expected ${EXPECTED_CLIENT_VERSION}-*, got ${version}"
  exit 1
fi
if [[ ! "$version" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid version"
  exit 1
fi

version_without_patch=$("$RUNNER_TEMP/bin/assets-dumper" version -s "$SERVER" --without-patch)
version_without_patch=${version_without_patch%-}
if [[ ! "$version_without_patch" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid version without patch"
  exit 1
fi

current=
if [[ -f "$SERVER.txt" ]]; then
  current=$(<"$SERVER.txt")
fi

skip=false
if [[ "${FORCE_UPDATE:-false}" != "true" ]]; then
  if [[ -z "${EXPECTED_CLIENT_VERSION:-}" && -n "$current" && "${version%%-*}" != "${current%%-*}" ]]; then
    echo "::notice title=Client Version Changed::Skipping automatic update from ${current%%-*} to ${version%%-*}"
    skip=true
  elif [[ "$current" == "$version" ]]; then
    skip=true
  elif gh release view "${SERVER}-${version}" >/dev/null 2>&1; then
    echo "::notice title=Release Already Exists::Skipping ${SERVER}-${version}"
    skip=true
  fi
fi

{
  echo "version=$version"
  echo "version_without_patch=$version_without_patch"
  echo "skip=$skip"
} >> "$GITHUB_OUTPUT"
echo "::notice title=Latest Resources Version::$version"

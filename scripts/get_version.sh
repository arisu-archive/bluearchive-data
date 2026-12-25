#!/usr/bin/env bash

set -euo pipefail

case "$SERVER" in
  japan) client=plana ;;
  global) client=arona ;;
  *) echo "::error::Unsupported server: $SERVER"; exit 1 ;;
esac

# definitions_version prints the game version that assets-dumper's module was generated from.
definitions_version() {
  local module="github.com/arisu-archive/${client}-$1" pinned directory
  pinned=$(go version -m "$RUNNER_TEMP/bin/assets-dumper" | awk -v m="$module" '$1 == "dep" && $2 == m { print $3 }')
  directory=$(go mod download -json "$module@$pinned" | jq -r .Dir)
  tr -d '\r\n' < "$directory/version.txt"
}

version=$("$RUNNER_TEMP/bin/assets-dumper" version -s "$SERVER")
if [[ -z "$version" && -z "${EXPECTED_CLIENT_VERSION:-}" ]]; then
  {
    echo "skip=true"
    echo "needs_version_bump=false"
  } >> "$GITHUB_OUTPUT"
  exit 0
fi
if [[ -n "${EXPECTED_CLIENT_VERSION:-}" && "$version" != "${EXPECTED_CLIENT_VERSION}-"* ]]; then
  echo "::error title=Unexpected Client Version::Expected ${EXPECTED_CLIENT_VERSION}-*, got ${version}"
  exit 1
fi
if [[ ! "$version" =~ ^[A-Za-z0-9._-]+$ || "$version" != *-* ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid version"
  exit 1
fi

version_without_patch="${version%%-*}"
patch="${version#*-}"
if [[ -z "$version_without_patch" || ! "$version_without_patch" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid version without patch"
  exit 1
fi
if [[ -z "$patch" || ! "$patch" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "::error title=Invalid Resources Version::assets-dumper returned an invalid patch version"
  exit 1
fi

printf '%s\n' "$version" > "$RUNNER_TEMP/version.txt"

current=
if [[ -f "$SERVER.txt" ]]; then
  current=$(<"$SERVER.txt")
fi

skip=false
needs_version_bump=false

# The data is right only if assets-dumper was built with the definitions of this very game version.
for module in flatbuffers dao; do
  built_for=$(definitions_version "$module")
  if [[ "$built_for" != "$version_without_patch" ]]; then
    message="${module} in assets-dumper is for ${built_for:-an unknown version}, the game is ${version_without_patch}"
    if [[ -n "${EXPECTED_CLIENT_VERSION:-}" ]]; then
      echo "::error title=Wrong Definitions::${message}"
      exit 1
    fi
    echo "::warning title=Waiting For Definitions::${message}"
    {
      echo "skip=true"
      echo "needs_version_bump=false"
    } >> "$GITHUB_OUTPUT"
    exit 0
  fi
done
if [[ "${FORCE_UPDATE:-false}" != "true" ]]; then
  if [[ "$current" == "$version" ]]; then
    skip=true
  elif gh release view "${SERVER}-${version}" >/dev/null 2>&1; then
    echo "::notice title=Release Already Exists::Skipping ${SERVER}-${version}"
    skip=true
    needs_version_bump=true
  fi
fi

if [[ "$skip" == "false" ]]; then
  needs_version_bump=true
fi

{
  echo "version=$version"
  echo "version_without_patch=$version_without_patch"
  echo "patch=$patch"
  echo "skip=$skip"
  echo "needs_version_bump=$needs_version_bump"
} >> "$GITHUB_OUTPUT"
echo "::notice title=Latest Resources Version::$version"

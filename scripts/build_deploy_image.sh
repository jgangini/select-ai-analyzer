#!/usr/bin/env bash
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
revision="${1:?Supply the full source commit SHA}"
image="${2:?Supply the local image tag}"
if [[ ! "$revision" =~ ^[a-f0-9]{40}$ ]] || [[ "$(git -C "$source_dir" rev-parse HEAD)" != "$revision" ]]; then
  printf '%s\n' 'The checkout must match the requested full commit SHA.' >&2
  exit 1
fi

# Only Git-tracked bytes enter the build context.
git -C "$source_dir" archive "$revision" |
  docker build --platform linux/amd64 \
    --label "org.opencontainers.image.source=https://github.com/jgangini/select-ai-analyzer" \
    --label "org.opencontainers.image.revision=$revision" \
    -t "$image" -

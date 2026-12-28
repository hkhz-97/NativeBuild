#!/bin/bash
# Run from the repository root. CI sets BASE_REVISION to the trusted base SHA.
set -euo pipefail

baseline=$(mktemp -d)
trap 'rm -rf "$baseline"' EXIT
set --
if [[ -n ${BASE_REVISION:-} && ! $BASE_REVISION =~ ^0+$ ]]; then
    [[ $BASE_REVISION =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid base revision" >&2; exit 1; }
    git cat-file -e "$BASE_REVISION^{commit}"
    if [[ -n $(git ls-tree "$BASE_REVISION" -- tests/agent/routes.json) ]]; then
        git show "$BASE_REVISION:tests/agent/routes.json" > "$baseline/routes.json"
        set -- --previous "$baseline/routes.json"
    fi
fi

cargo build --locked --release
cargo test --locked --bin nativebuild agent::
cargo test --locked --bin nativebuild discovery_history
cargo test --locked --test catalog
python3 -B tests/check_registry.py
python3 -B tests/agent/qualify.py
binary="${CARGO_TARGET_DIR:-target}/release/nativebuild"
python3 -B tests/agent/mcp_client.py --binary "$binary" --list "$baseline/tools.json"
python3 -B tests/agent/coverage.py --binary "$binary" --tools "$baseline/tools.json" "$@"

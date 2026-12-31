#!/bin/bash
# Install NativeBuild for this user and connect the coding clients on this Mac.
# Run it again to update, or from another project to add that project.
set -euo pipefail

REPOSITORY=https://github.com/hkhz-97/NativeBuild
CLIENTS="claude-code codex cursor opencode"

usage() {
    cat <<'TEXT'
Usage: install.sh [--project DIR]... [--no-agents] [--binary FILE]
       install.sh --uninstall

  --project DIR  Let coding clients use this checkout. Default: the Git checkout you are in
  --no-agents    Install only the command
  --binary FILE  Install this release binary instead of building from GitHub
  --uninstall    Remove the command, skills and MCP entries
TEXT
}
fail() { echo "$1" >&2; exit 1; }
field() { plutil -extract "$1" raw -o - - 2>/dev/null; }

profile() {
    case $1 in
        claude-code) echo "${CLAUDE_CONFIG_DIR:-$HOME/.claude}" ;;
        codex) echo "${CODEX_HOME:-$HOME/.codex}" ;;
        cursor) echo "$HOME/.cursor" ;;
        opencode) echo "$HOME/.config/opencode" ;;
    esac
}

# Each change is a dry run first. Its digest then applies exactly that change.
change() {
    local review approval
    review=$("$nb" agent "$@") || return 1
    approval=$(field approval <<<"$review") || return 1
    "$nb" agent "$@" --approve "$approval" >/dev/null
}

# Projects that this client already offers and that still exist.
offered() {
    local status=$1 client=$2 i=0 j name root
    while name=$(field "clients.$i.client" <<<"$status"); do
        if [[ $name == "$client" ]]; then
            j=0
            while root=$(field "clients.$i.roots.$j" <<<"$status"); do
                [[ ! -d $root ]] || printf '%s\n' "$root"
                j=$((j + 1))
            done
        fi
        i=$((i + 1))
    done
}

connect() {
    local status client root found="" failed="" connected=""
    status=$("$nb" agent status)
    for client in $CLIENTS; do
        [[ -d $(profile "$client") ]] || continue
        found=yes
        local args=(install "$client")
        while IFS= read -r root; do
            [[ -z $root ]] || args+=(--root "$root")
        done < <({ offered "$status" "$client"; printf '%s' "$projects"; } | sort -u)
        if change "${args[@]}"; then
            echo "Connected $client"
            connected=yes
        else
            echo "Skipped $client. See the message above." >&2
            failed=yes
        fi
    done
    [[ -n $found ]] || echo "Found no Claude Code, Codex, Cursor or OpenCode profile. Run this again after you start one."
    if [[ -n $projects ]]; then
        printf 'Project: %s\n' "${projects%$'\n'}"
    elif [[ -n $connected ]]; then
        echo "No project added. Run this again inside a Git checkout, or pass --project DIR."
    fi
    [[ -z $connected ]] || echo "Restart your coding clients. They can inspect a project, but cannot run code without your approval."
    [[ -z $failed ]]
}

remove() {
    [[ -x $nb && ! -L $nb ]] || fail "No NativeBuild from this script at $nb."
    local status client i=0
    status=$("$nb" agent status)
    while client=$(field "clients.$i.client" <<<"$status"); do
        if [[ $(field "clients.$i.state" <<<"$status") != absent ]]; then
            change uninstall "$client" || fail "Could not disconnect $client. The command stays installed."
            echo "Disconnected $client"
        fi
        i=$((i + 1))
    done
    rm -f "$nb"
    echo "Removed $nb. Project state in ~/.nativebuild is unchanged."
}

add_project() {
    local path
    path=$(cd "$1" 2>/dev/null && pwd -P) || fail "No such directory: $1"
    projects+=$path$'\n'
}

main() {
    local agents=yes binary="" uninstall="" top bin
    nb=$HOME/.local/bin/nativebuild
    projects=""
    while [[ $# -gt 0 ]]; do
        case $1 in
            --project) [[ $# -ge 2 ]] || fail "--project needs a directory."; add_project "$2"; shift ;;
            --binary) [[ $# -ge 2 ]] || fail "--binary needs a file."; binary=$2; shift ;;
            --no-agents) agents="" ;;
            --uninstall) uninstall=yes ;;
            -h | --help) usage; return ;;
            *) usage >&2; exit 2 ;;
        esac
        shift
    done
    [[ $(uname -sm) == "Darwin arm64" ]] || fail "NativeBuild needs an Apple silicon Mac."
    if [[ -n $uninstall ]]; then remove; return; fi
    [[ ! -L $nb ]] || fail "$nb belongs to another installation. Nothing changed."

    mkdir -p "$HOME/.local/bin"
    bin=$(cd "$HOME/.local/bin" && pwd -P)
    if [[ -z $projects ]] && top=$(git rev-parse --show-toplevel 2>/dev/null); then
        # A checkout around the command, such as a home directory in Git, could replace it.
        [[ $bin/ == "$(cd "$top" && pwd -P)"/* ]] || add_project "$top"
    fi

    work=$(mktemp -d "$bin/.nativebuild.XXXXXX")
    trap 'rm -rf "$work"' EXIT
    if [[ -n $binary ]]; then
        cp "$binary" "$work/nativebuild"
    else
        xcode-select -p >/dev/null 2>&1 || fail "Install Apple's command line tools first: xcode-select --install"
        command -v cargo >/dev/null || fail "Install Rust first: https://rustup.rs"
        echo "Building NativeBuild. This can take a few minutes."
        cargo install --git "$REPOSITORY" --locked --quiet --no-track --root "$work/build" nativebuild </dev/null
        mv "$work/build/bin/nativebuild" "$work/nativebuild"
    fi
    chmod 755 "$work/nativebuild"
    "$work/nativebuild" --version >/dev/null || fail "The new command does not start. Nothing changed."
    mv -f "$work/nativebuild" "$nb"
    echo "Installed $("$nb" --version) in $nb"
    case ":$PATH:" in
        *":$HOME/.local/bin:"*) ;;
        *) echo "Add it to your PATH: echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.zshrc" ;;
    esac
    [[ -z $agents ]] || connect
}

# Bash reads this line last, so an interrupted download runs nothing.
main "$@"

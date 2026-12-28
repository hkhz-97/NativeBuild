#!/bin/bash
# Install, roll back or remove one user's NativeBuild. Needs no root access.
set -euo pipefail

usage() { echo "Usage: install.sh install|rollback|uninstall|status [PREFIX]" >&2; exit 2; }
fail() { echo "$1" >&2; exit 1; }

[[ $# -ge 1 && $# -le 2 ]] || usage
prefix=${2:-$HOME/.local}
[[ $prefix == /* ]] || fail "Use an absolute prefix."
root=$prefix/lib/nativebuild
link=$prefix/bin/nativebuild

# Replace a link in one step, so a crash leaves the old or the new target.
point() {
    ln -s "$1" "$2.new.$$"
    mv -fh "$2.new.$$" "$2"
}
target() { [[ -L $root/$1 ]] && readlink "$root/$1" || true; }
owned() { [[ ! -e $link && ! -L $link ]] || [[ $(readlink "$link" 2>/dev/null) == "$root/current/bin/nativebuild" ]]; }
known() { [[ $1 =~ ^versions/[0-9A-Za-z.+-]+$ && -x $root/$1/bin/nativebuild ]]; }

case $1 in
install)
    here=$(cd "$(dirname "$0")" && pwd -P)
    [[ $(uname -sm) == "Darwin arm64" ]] || fail "This package needs an Apple silicon Mac."
    (cd "$here" && shasum -a 256 --quiet -c SHA256SUMS) || fail "The package is incomplete or changed."
    codesign --verify --strict "$here/bin/nativebuild" || fail "The signature is invalid."
    owned || fail "$link belongs to another installation. Nothing changed."
    sum=$(shasum -a 256 "$here/SHA256SUMS" | cut -c1-12)
    version=$("$here/bin/nativebuild" --version | cut -d' ' -f2)
    name=versions/$version-$sum
    mkdir -p "$root/versions" "$prefix/bin"
    if [[ ! -d $root/$name ]]; then
        stage=$(mktemp -d "$root/versions/.stage.XXXXXX")
        trap 'rm -rf "$stage"' EXIT
        cp -R "$here/." "$stage/"
        mv "$stage" "$root/$name"
        trap - EXIT
    fi
    old=$(target current)
    if [[ $old != "$name" ]]; then
        [[ -z $old ]] || point "$old" "$root/previous"
        point "$name" "$root/current"
    fi
    point "$root/current/bin/nativebuild" "$link"
    echo "Installed $name"
    ;;
rollback)
    old=$(target current)
    new=$(target previous)
    known "$new" || fail "No previous version to restore."
    "$root/$new/bin/nativebuild" --version >/dev/null || fail "The previous version does not start. Nothing changed."
    point "$new" "$root/current"
    point "$old" "$root/previous"
    echo "Restored $new"
    ;;
uninstall)
    owned || fail "$link belongs to another installation. Nothing changed."
    rm -f "$link"
    [[ ! -d $root ]] || rm -rf "$root"
    echo "Removed NativeBuild. Project state in ~/.nativebuild is unchanged."
    ;;
status)
    current=$(target current)
    echo "current: ${current:-none}"
    previous=$(target previous)
    echo "previous: ${previous:-none}"
    ;;
*) usage ;;
esac

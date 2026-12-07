#!/usr/bin/env sh
# Install the offline runtime allowlist and CLI symlink.
set -eu

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)"
force=0
dry_run=0
for option do
    case "$option" in
        --force) force=1 ;;
        --dry-run) dry_run=1 ;;
        -h|--help) printf 'Usage: %s [--dry-run] [--force]\n' "$0"; exit 0 ;;
        *) printf 'Usage: %s [--dry-run] [--force]\n' "$0" >&2; exit 2 ;;
    esac
done

managed() {
    if [ -L "$1" ]; then
        link=$(readlink "$1") || return 1
        case "$link" in
            /*) ;;
            *) link="$(dirname -- "$1")/$link" ;;
        esac
        if [ -d "$link" ]; then
            physical="$(CDPATH= cd -- "$link" && pwd -P)" || return 1
        else
            parent="$(CDPATH= cd -- "$(dirname -- "$link")" && pwd -P)" || return 1
            physical="$parent/$(basename -- "$link")"
        fi
        case "$physical" in
            "$REPO_ROOT"|"$REPO_ROOT"/*) return 0 ;;
        esac
    elif [ -d "$1" ] && [ -f "$1/.harness-doctor-managed" ]; then
        return 0
    fi
    return 1
}

physical_path() {
    dir=$(dirname -- "$1")
    rest=$(basename -- "$1")
    while [ ! -d "$dir" ]; do
        rest="$(basename -- "$dir")/$rest"
        dir=$(dirname -- "$dir")
    done
    dir="$(CDPATH= cd -- "$dir" && pwd -P)" || return 1
    printf '%s/%s\n' "${dir%/}" "$rest"
}

overlaps_repo() {
    physical=$(physical_path "$1") || return 0
    case "$physical" in
        "$REPO_ROOT"|"$REPO_ROOT"/*) return 0 ;;
    esac
    case "$REPO_ROOT" in
        "$physical"/*) return 0 ;;
    esac
    return 1
}

check_target() {
    if overlaps_repo "$1"; then
        printf 'Refusing to replace %s because it overlaps the checkout %s.\n' "$1" "$REPO_ROOT" >&2
        exit 1
    fi
    if [ -e "$1" ] || [ -L "$1" ]; then
        if [ "$force" -ne 1 ] && ! managed "$1"; then
            printf 'Refusing to replace unmanaged target %s. Use --force to replace it.\n' "$1" >&2
            exit 1
        fi
    fi
}

install_skill() {
    target=$1
    if [ "$dry_run" -eq 1 ]; then
        printf '[dry-run] Install runtime allowlist in %s\n' "$target"
        return
    fi
    parent=$(dirname -- "$target")
    mkdir -p -- "$parent"
    stage=$(mktemp -d "$parent/.harness-doctor.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    mkdir -p -- "$stage/scripts" "$stage/primitives" "$stage/harness_doctor/adapters"
    for entry in SKILL.md scripts/harness-doctor primitives/README.md VERSION LICENSE; do
        ln -s -- "$REPO_ROOT/$entry" "$stage/$entry"
    done
    for source in "$REPO_ROOT"/harness_doctor/*.py "$REPO_ROOT"/harness_doctor/adapters/*.py; do
        [ -f "$source" ] && [ ! -L "$source" ] || continue
        ln -s -- "$source" "$stage/${source#"$REPO_ROOT"/}"
    done
    printf 'Managed by harness-doctor\n' > "$stage/.harness-doctor-managed"
    check_target "$target"
    rm -rf -- "$target"
    mv -- "$stage" "$target"
    trap - EXIT
    printf 'Installed skill in %s\n' "$target"
}

set -- "$HOME/.agents/skills/harness-doctor"
claude_root=${CLAUDE_CONFIG_DIR:-"$HOME/.claude"}
case "$claude_root" in '~/'*) claude_root="$HOME/${claude_root#*/}" ;; esac
if [ -n "${CLAUDE_CONFIG_DIR:-}" ] || [ -d "$claude_root" ]; then
    set -- "$@" "$claude_root/skills/harness-doctor"
fi
if [ -n "${CODEX_HOME:-}" ]; then
    codex_root=$CODEX_HOME
    case "$codex_root" in '~/'*) codex_root="$HOME/${codex_root#*/}" ;; esac
    if [ "$codex_root" != "$HOME/.agents" ] && [ "$codex_root" != "$claude_root" ]; then
        set -- "$@" "$codex_root/skills/harness-doctor"
    fi
fi
if [ -d "$HOME/.gemini/config" ] || [ -d "$HOME/.gemini/antigravity" ]; then
    set -- "$@" "$HOME/.gemini/config/skills/harness-doctor"
fi
cli="$HOME/.local/bin/harness-doctor"
for target do
    check_target "$target"
done
check_target "$cli"

for target do
    install_skill "$target"
done
if [ "$dry_run" -eq 1 ]; then
    printf '[dry-run] Install CLI at %s\n' "$cli"
else
    mkdir -p -- "$(dirname -- "$cli")"
    check_target "$cli"
    rm -rf -- "$cli"
    ln -s -- "$REPO_ROOT/scripts/harness-doctor" "$cli"
    printf 'Installed CLI at %s\n' "$cli"
fi
case ":${PATH:-}:" in
    *":$HOME/.local/bin:"*|*":$HOME/.local/bin/:"*) ;;
    *) printf '%s\n' 'Add the CLI to PATH with export PATH="$HOME/.local/bin:$PATH".' ;;
esac

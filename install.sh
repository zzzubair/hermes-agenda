#!/bin/sh
# Installs agenda for the coding agents on this machine (https://github.com/zzzubair/hermes-agenda):
#
#   curl -fsSL https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/install.sh | sh
#
# It clones the repo into ~/.local/share/agenda ($AGENDA_HOME to pick another folder), or updates
# the clone already there; links ~/.local/bin/agenda to it; then runs `agenda setup`, which shows
# what it will change in each agent's config and asks first. Arguments go to setup:
#   | sh -s -- --dry-run          only show what it would change
#   | sh -s -- --yes              don't ask
#   | sh -s -- --agent claude     only these agents
# Later: `agenda update` updates it, `agenda doctor` checks it, `agenda uninstall` takes it out of
# your agents (then delete ~/.local/bin/agenda and the clone). Hermes installs it its own way:
# `hermes plugins install agenda`.
set -eu

main() {
    repo=${AGENDA_REPO:-https://github.com/zzzubair/hermes-agenda}
    dest=${AGENDA_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/agenda}
    case $dest in
        /*) ;;
        *) dest=$(pwd -P)/$dest ;;  # the link in ~/.local/bin needs the whole path
    esac
    bindir=$HOME/.local/bin

    command -v git >/dev/null 2>&1 || die "git isn't installed"
    command -v python3 >/dev/null 2>&1 || die "python3 isn't installed (agenda needs Python 3.10 or later)"
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
        || die "agenda needs Python 3.10 or later; python3 here is $(python3 -V 2>&1)"

    if [ -d "$dest" ] && [ -z "$(ls -A "$dest")" ]; then
        rmdir "$dest"  # an empty folder: clone into it
    fi
    if [ -e "$dest" ] || [ -L "$dest" ]; then
        top=$(git -C "$dest" rev-parse --show-toplevel 2>/dev/null || true)
        if [ ! -f "$dest/core/agenda.py" ] || [ -z "$top" ] || [ "$(cd "$top" && pwd -P)" != "$(cd "$dest" && pwd -P)" ]; then
            die "$dest is already there and isn't a clone of agenda; move it, or set AGENDA_HOME to another folder"
        fi
        say "agenda install: updating the clone in $dest"
        git -C "$dest" -c merge.autostash=false -c rebase.autostash=false -c pull.rebase=false pull --ff-only --quiet \
            || die "couldn't update $dest (see git's message above); nothing else was changed"
    else
        say "agenda install: cloning $repo into $dest"
        mkdir -p "$(dirname "$dest")"
        git clone --quiet "$repo" "$dest" || die "git clone failed; nothing else was changed"
    fi

    agenda=$dest/bin/agenda
    link=$bindir/agenda
    if [ -L "$link" ] && [ "$(readlink "$link")" = "$agenda" ]; then
        :
    elif [ -e "$link" ] || [ -L "$link" ]; then
        say "note: $link is already there and isn't this clone; left as is (run $agenda instead of \`agenda\`)"
    else
        mkdir -p "$bindir"
        ln -s "$agenda" "$link"
        case ":$PATH:" in
            *":$bindir:"*) ;;
            *) say "note: $bindir isn't on your PATH: add it to use \`agenda\`, or run $agenda" ;;
        esac
    fi

    # the script itself may be arriving on stdin (curl | sh): setup reads its answer from the terminal
    rc=0
    if [ -t 0 ]; then
        "$agenda" setup "$@" || rc=$?
    elif (exec </dev/tty) 2>/dev/null; then
        "$agenda" setup "$@" </dev/tty || rc=$?
    else
        "$agenda" setup "$@" </dev/null || rc=$?
    fi
    say ""
    say "agenda is in $dest. \`agenda doctor\` checks it, \`agenda update\` updates it, \`agenda uninstall\` takes it out of your agents."
    return "$rc"
}

say() { printf '%s\n' "$*"; }
die() { printf 'agenda install: %s\n' "$*" >&2; exit 1; }

main "$@"

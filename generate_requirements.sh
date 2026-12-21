#!/bin/bash
#
# generate_requirements.sh — single project entry point.
#
# Merges the former run.sh + dispatcher.sh + venv manager:
#   * manages the project Python venv (setup / mount / update / freeze)
#   * dispatches framework modes to <framework>/dispatcher.py
#
# The venv scheme is selected by SETUP in config.ini [Target]:
#   SETUP = remote  -> config.ini venv scheme:
#                        REMOTE_VENV  server venv, REQUIRED for the remote
#                                     scheme (NEVER <REMOTE_DIR>/.venv)
#                        LOCAL_VENV   local mount point of REMOTE_VENV
#   SETUP = local   -> requirements.ini legacy scheme (venv_dir/use_mounted)
# Default: remote when config.ini is present, local otherwise.
#
# Usage:
#   ./generate_requirements.sh                    venv update (+ legacy run_script)
#   ./generate_requirements.sh setup [--remote]   ensure REMOTE_VENV exists + deps
#   ./generate_requirements.sh venv  [--remote]   update the project venv
#   ./generate_requirements.sh --g                freeze -> requirements-<ts>.txt
#   ./generate_requirements.sh --update           force venv reinstall
#   ./generate_requirements.sh --self-update      replace this script COPY from
#                                                 the framework (symlink: no-op)
#   ./generate_requirements.sh --mount            mount REMOTE_VENV -> LOCAL_VENV
#   ./generate_requirements.sh --unmount          unmount the venv mirror
#   ./generate_requirements.sh --help
#   ./generate_requirements.sh symlink [dir]      link this script into <dir>
#                                                 (default: current directory)
#   ./generate_requirements.sh <mode> [args...]   pipeline | debug | manager |
#                                                 server | delete-logs | mount |
#                                                 tester | gen | sync-fw |
#                                                 push | help
#
# Path independence: the framework is ALWAYS the parent of this script's own
# directory (rootscript/generate_requirements.sh -> <framework>), so the script
# needs no hardcoded path. config.ini FRAMEWORK_DIR_LOCAL / FRAMEWORK_DIR_SERVER
# and requirements.ini framework_dir are honoured when present; the last-resort
# fallback is ~/.frmwrk_py. Every run prints the framework home; a COPY that is
# older than the framework's rootscript script prints a --self-update notice.
set -euo pipefail

ORIG_PWD="$PWD"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Honour an explicit PROJECT_ROOT so the framework script can be run "directly"
# against a project's own config.ini/requirements.ini (e.g. on the server).
PROJECT_ROOT="${PROJECT_ROOT:-$SCRIPT_DIR}"
cd "$PROJECT_ROOT"

# ---------------------------------------------------------------------------
# Self-location (path independence): the framework is ALWAYS the parent of this
# script's real directory. Resolve symlinks so a project that links this script
# still finds the framework that physically holds it — no hardcoded path, no
# dependency on config.ini for THIS machine's framework.
#   ~/.frmwrk_py/rootscript/generate_requirements.sh  ->  ~/.frmwrk_py
# ---------------------------------------------------------------------------
SELF_REAL="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || true)"
[ -n "$SELF_REAL" ] || SELF_REAL="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
SELF_DIR="$(cd "$(dirname "$SELF_REAL")" && pwd)"
FW_SELF=""
if [ -f "$SELF_DIR/../dispatcher.py" ]; then
    FW_SELF="$(cd "$SELF_DIR/.." && pwd)"
fi

CONFIG_INI="$PROJECT_ROOT/config.ini"
REQ_INI="$PROJECT_ROOT/requirements.ini"
DEFAULT_REQ="$PROJECT_ROOT/requirements.txt"

HAS_CONFIG=false
[ -f "$CONFIG_INI" ] && HAS_CONFIG=true

FORCE_UPDATE=false

# ---------------------------------------------------------------------------
# ini helpers
# ---------------------------------------------------------------------------
ini_get() {  # ini_get <file> <KEY>  -> value (section-agnostic)
    local file="$1" key="$2" line value
    [ -f "$file" ] || { printf ''; return 0; }
    line=$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "$file" | tail -n 1 || true)
    [ -z "$line" ] && { printf ''; return 0; }
    value="${line#*=}"
    value="${value%%#*}"      # inline comment
    value="${value%%;*}"      # ini-style comment
    value=$(printf '%s' "$value" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
    printf '%s' "$value"
}

expand_path() {  # expand_path <value> : ~ and HOME/LOCAL_DIR/REMOTE_DIR tokens
    local v="${1:-}"
    v="${v/#\~/$HOME}"
    [ -z "$v" ] && { printf ''; return 0; }
    v="${v//\$\{HOME\}/$HOME}";            v="${v//\$HOME/$HOME}"
    v="${v//\$\{LOCAL_DIR\}/$LOCAL_DIR}";  v="${v//\$LOCAL_DIR/$LOCAL_DIR}"
    v="${v//\$\{REMOTE_DIR\}/$REMOTE_DIR}"; v="${v//\$REMOTE_DIR/$REMOTE_DIR}"
    case "$v" in
        HOME)         v="$HOME" ;;
        LOCAL_DIR)    v="$LOCAL_DIR" ;;
        LOCAL_DIR/*)  v="$LOCAL_DIR/${v#LOCAL_DIR/}" ;;
        REMOTE_DIR)   v="$REMOTE_DIR" ;;
        REMOTE_DIR/*) v="$REMOTE_DIR/${v#REMOTE_DIR/}" ;;
    esac
    printf '%s' "$v"
}

is_yes() {
    case "${1,,}" in
        yes|true|1|on) return 0 ;;
        *)             return 1 ;;
    esac
}

# ---------------------------------------------------------------------------
# Load configuration (config.ini preferred, requirements.ini fallback)
# ---------------------------------------------------------------------------
LOCAL_DIR=""; REMOTE_DIR=""; REMOTE_USER=""; REMOTE_IP=""
SSH_KEY=""; REMOTE_VENV=""; LOCAL_VENV=""
FW_LOCAL=""; FW_SERVER=""

if [ "$HAS_CONFIG" = true ]; then
    LOCAL_DIR="$(expand_path "$(ini_get "$CONFIG_INI" LOCAL_DIR)")"
    REMOTE_DIR="$(expand_path "$(ini_get "$CONFIG_INI" REMOTE_DIR)")"
    REMOTE_USER="$(ini_get "$CONFIG_INI" REMOTE_USER)"
    REMOTE_IP="$(ini_get "$CONFIG_INI" REMOTE_IP)"
    SSH_KEY="$(expand_path "$(ini_get "$CONFIG_INI" SSH_KEY)")"
    REMOTE_VENV="$(expand_path "$(ini_get "$CONFIG_INI" REMOTE_VENV)")"
    LOCAL_VENV="$(expand_path "$(ini_get "$CONFIG_INI" LOCAL_VENV)")"
    FW_LOCAL="$(expand_path "$(ini_get "$CONFIG_INI" FRAMEWORK_DIR_LOCAL)")"
    FW_SERVER="$(expand_path "$(ini_get "$CONFIG_INI" FRAMEWORK_DIR_SERVER)")"
fi

RUN_SCRIPT="$(ini_get "$REQ_INI" run_script)"
USE_MOUNTED="$(ini_get "$REQ_INI" use_mounted)"
# Project entry file to run/debug (config.ini; never hardcoded).
RUN_FILE="$(ini_get "$CONFIG_INI" RUN_FILE)"
REQ_VENV="$(expand_path "$(ini_get "$REQ_INI" venv_dir)")"
# Shared framework home from requirements.ini (~ expanded to $HOME). Used as
# the framework fallback when config.ini has no FRAMEWORK_DIR_* (offline / no
# config.ini) and printed on every run together with FRAMEWORK_DIR_LOCAL/SERVER.
FW_DIR_INI="$(expand_path "$(ini_get "$REQ_INI" framework_dir)")"
[ -n "$FW_DIR_INI" ] || FW_DIR_INI="${FW_SELF:-$HOME/.frmwrk_py}"

# ---------------------------------------------------------------------------
# Venv scheme selector: SETUP=remote -> config.ini, SETUP=local -> requirements.ini
# ---------------------------------------------------------------------------
SETUP="$(ini_get "$CONFIG_INI" SETUP)"
if [ "$HAS_CONFIG" != true ]; then
    SETUP=local                       # no config.ini -> legacy scheme only
elif [ -z "$SETUP" ]; then
    SETUP=remote                      # config.ini present -> remote by default
fi
case "$SETUP" in
    remote|local) ;;
    *) SETUP=remote ;;
esac
USE_CONFIG=false
[ "$SETUP" = remote ] && USE_CONFIG=true

# Which side are we on? (remote: REMOTE_DIR exists here, LOCAL_DIR does not)
SIDE=local
if [ -n "$REMOTE_DIR" ] && [ -d "$REMOTE_DIR" ] \
   && { [ -z "$LOCAL_DIR" ] || [ ! -d "$LOCAL_DIR" ]; }; then
    SIDE=remote
fi

# Framework dir that exists on THIS machine. Path independence: self-location
# (the framework is the parent of this script's dir) first, then config.ini,
# then requirements.ini, then ~/.frmwrk_py as the last-resort fallback.
FW=""
for cand in "$FW_SELF" "$FW_LOCAL" "$FW_SERVER" "$FW_DIR_INI" "${REMOTEPY_DIR:-}" "$HOME/.frmwrk_py"; do
    if [ -n "$cand" ] && [ -f "$cand/dispatcher.py" ]; then
        FW="$cand"
        break
    fi
done

# The framework's canonical entry script, and whether THIS file is a COPY of it
# (a copy can be refreshed with --self-update; a symlink never needs it).
FW_SCRIPT=""
[ -n "$FW" ] && FW_SCRIPT="$FW/rootscript/generate_requirements.sh"
SCRIPT_IS_COPY=false
if [ ! -L "${BASH_SOURCE[0]}" ] && [ "$SELF_REAL" != "$FW_SCRIPT" ]; then
    SCRIPT_IS_COPY=true
fi

# Fail clearly when a framework-dependent action runs without a framework.
# Venv management via requirements.ini/config.ini does NOT need the framework;
# only dispatch/mount/sync do. Scenario: this script was COPIED into a project
# dir (self-location finds no dispatcher.py) and neither config.ini nor
# requirements.ini points at a framework.
require_framework() {
    [ -n "$FW" ] && return 0
    echo "generate_requirements.sh: RemotePy framework not specified and not found." >&2
    echo "  self (script_dir/..)  : ${FW_SELF:-<not inside a framework>}" >&2
    echo "  config.ini            : FRAMEWORK_DIR_LOCAL=${FW_LOCAL:-<unset>}  FRAMEWORK_DIR_SERVER=${FW_SERVER:-<unset>}" >&2
    echo "  requirements.ini      : framework_dir=${FW_DIR_INI:-<unset>}" >&2
    echo "  fallback              : $HOME/.frmwrk_py  (not found)" >&2
    echo "  -> set FRAMEWORK_DIR_LOCAL in $CONFIG_INI, framework_dir in $REQ_INI," >&2
    echo "     or place the framework at $HOME/.frmwrk_py." >&2
    echo "  (venv management via requirements.ini/config.ini still works without it.)" >&2
    return 1
}

# Effective venv dir on THIS side.
if [ "$USE_CONFIG" = true ]; then
    if [ "$SIDE" = remote ]; then
        # Remote scheme uses REMOTE_VENV ONLY (validated by require_remote_venv).
        VENV_DIR="$REMOTE_VENV"
    else
        VENV_DIR="${LOCAL_VENV:-${LOCAL_DIR:-$PROJECT_ROOT}}"
    fi
    VENV_SOURCE="config.ini (SETUP=remote)"
else
    VENV_DIR="${REQ_VENV:-$PROJECT_ROOT/.venv}"
    VENV_SOURCE="requirements.ini (SETUP=local)"
fi

require_remote_venv() {
    if [ -z "$REMOTE_VENV" ]; then
        echo "Error: REMOTE_VENV is not set in $CONFIG_INI [Target]." >&2
        echo "  The remote scheme uses REMOTE_VENV only — there is no" >&2
        echo "  <REMOTE_DIR>/.venv fallback. Set REMOTE_VENV and retry." >&2
        exit 1
    fi
}

# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------
show_help() {
    cat <<EOF
Usage: $0 [setup [--remote]] | [venv [--remote]] | [OPTIONS] | [mode [args...]]

Venv scheme is selected by SETUP in config.ini [Target]:
  SETUP = remote  use config.ini REMOTE_VENV / LOCAL_VENV (default)
  SETUP = local   use requirements.ini venv_dir / use_mounted (legacy)

Venv management:
  setup           Ensure REMOTE_VENV exists on the server (create with
                  python3 -m venv when missing) and install requirements.txt +
                  debugpy into it, using ONLY config.ini. Mounts LOCAL_VENV
                  locally unless --remote is given.
  venv            Update the project venv (mounts LOCAL_VENV from REMOTE_VENV
                  when SETUP=remote, then updates it on the server).
  --g             Freeze the current venv -> requirements-<timestamp>.txt
  --update        Force a clean reinstall of the venv (ignores the cache)
  --self-update   Replace THIS generate_requirements.sh COPY with the framework's
                  rootscript/generate_requirements.sh (no-op for a symlink or the
                  framework's own script). A newer-version notice prints each run.
  --mount         Mount REMOTE_VENV onto LOCAL_VENV (SETUP=remote) or link the
                  legacy requirements.ini venv_dir into ./.venv (SETUP=local)
  --unmount       Detach the venv mirror
  --where         Print the resolved side/framework/venv paths and exit
  --help          This help

Script linking (offline use):
  symlink [dir]   Create a symlink named generate_requirements.sh in <dir>
                  (default: the current directory) pointing back to this
                  script, so a project WITHOUT config.ini can still use it
                  offline (e.g. venv management via requirements.ini).

Framework home (also printed on every run):
  self            the framework is the parent of this script's directory
                  (rootscript/..), so a symlinked project is path-independent.
  framework_dir   requirements.ini [framework_dir] (~ expanded; default
                  ~/.frmwrk_py) — used when the script is not inside a framework.
  FRAMEWORK_DIR_LOCAL / FRAMEWORK_DIR_SERVER   config.ini [Framework];
                  the first one that exists on this machine wins.

Framework modes (delegated to <framework>/dispatcher.py):
  pipeline | debug | manager | server | delete-logs | mount | tester | gen |
  sync-fw | push | help
  e.g.  $0 manager start        $0 debug <RUN_FILE>         $0 tester
        $0 sync-fw              # push the framework to the server
        $0 push [--dry-run]     # HARD push LOCAL_DIR -> REMOTE_DIR (overwrite,
                                # never delete; prompts 'yes' unless --yes)

Relative paths:
  Any ./dir1/dir2/... argument is resolved from the project root, so
  e.g.  $0 debug ./dir1/dir2/app.py   works for code in ./dir1/dir2.

Notes:
  * SETUP=remote (default): the server venv is REMOTE_VENV — never
    <REMOTE_DIR>/.venv. On the server (REMOTE_DIR present, LOCAL_DIR absent)
    deps install straight into REMOTE_VENV; locally the mirror is mounted and
    the server venv is set up/updated over SSH.
  * SETUP=local: requirements.ini drives a purely local venv.
EOF
}

# ---------------------------------------------------------------------------
# Framework dispatch (former run.sh + dispatcher.sh)
# ---------------------------------------------------------------------------
dispatch() {
    require_framework || exit 1
    export PROJECT_ROOT CONFIG_INI
    exec python3 "$FW/dispatcher.py" "$@"
}

# ---------------------------------------------------------------------------
# Framework home banner (printed on every run)
# ---------------------------------------------------------------------------
print_framework_home() {
    local fw_local="${FW_LOCAL:-$FW_DIR_INI}"
    local fw_server="${FW_SERVER:-$FW_DIR_INI}"
    echo "[RemotePy] framework home:"
    echo "  self (script_dir/..)                = ${FW_SELF:-<not inside a framework>}"
    echo "  requirements.ini framework_dir      = ${FW_DIR_INI:-<unset>}"
    echo "  FRAMEWORK_DIR_LOCAL  (this machine) = ${fw_local:-<unset>}"
    echo "  FRAMEWORK_DIR_SERVER (server)       = ${fw_server:-<unset>}"
    echo "  framework used this run             = ${FW:-<not found>}"
}

# Notice (each run) when THIS file is a copy and the framework has a newer one.
maybe_notice_script_update() {
    [ "$SCRIPT_IS_COPY" = true ] || return 0
    [ -n "$FW_SCRIPT" ] && [ -f "$FW_SCRIPT" ] || return 0
    [ "$FW_SCRIPT" -nt "$SELF_REAL" ] || return 0
    echo "[RemotePy] note: a newer generate_requirements.sh is available."
    echo "  framework copy : $FW_SCRIPT  ($(date -r "$FW_SCRIPT" '+%Y-%m-%d %H:%M'))"
    echo "  this copy      : $SELF_REAL  ($(date -r "$SELF_REAL" '+%Y-%m-%d %H:%M'))"
    echo "  run './generate_requirements.sh --self-update' to update this copy."
}

# --self-update: replace this COPY with the framework's rootscript script.
do_self_update() {
    require_framework || exit 1
    if [ -z "$FW_SCRIPT" ] || [ ! -f "$FW_SCRIPT" ]; then
        echo "generate_requirements.sh: framework script not found: ${FW_SCRIPT:-<unset>}" >&2
        exit 1
    fi
    if [ -L "${BASH_SOURCE[0]}" ]; then
        echo "This entry is a symlink -> $SELF_REAL (the framework script); nothing to update."
        exit 0
    fi
    if [ "$SELF_REAL" = "$FW_SCRIPT" ]; then
        echo "This IS the framework script ($FW_SCRIPT); nothing to update."
        exit 0
    fi
    if [ ! "$FW_SCRIPT" -nt "$SELF_REAL" ]; then
        echo "Already up to date: $SELF_REAL (framework copy is not newer)."
        exit 0
    fi
    local tmp
    tmp="$(mktemp "${SELF_REAL}.XXXXXX")" || {
        echo "generate_requirements.sh: cannot create a temp file next to $SELF_REAL" >&2
        exit 1
    }
    cp -f "$FW_SCRIPT" "$tmp"
    chmod --reference="$SELF_REAL" "$tmp" 2>/dev/null || chmod +x "$tmp"
    mv -f "$tmp" "$SELF_REAL"
    echo "Updated $SELF_REAL from $FW_SCRIPT."
}

# ---------------------------------------------------------------------------
# Mount / unmount
# ---------------------------------------------------------------------------
mount_legacy() {
    local target="$1" mp="$PROJECT_ROOT/.venv"
    [ -n "$target" ] || { echo "No venv_dir configured in $REQ_INI."; return 1; }
    [ -d "$target" ] || { mkdir -p "$(dirname "$target")"; python3 -m venv "$target"; }
    if [ -L "$mp" ]; then
        if [ "$(readlink "$mp")" = "$target" ]; then
            echo "$mp is already mounted -> $target"
        else
            rm "$mp"; ln -s "$target" "$mp"; echo "Re-mounted $mp -> $target"
        fi
    elif [ -d "$mp" ]; then
        echo "Warning: $mp exists as a real directory and will NOT be replaced."
        return 1
    else
        ln -s "$target" "$mp"; echo "Mounted $mp -> $target"
    fi
}

unmount_legacy() {
    local mp="$PROJECT_ROOT/.venv"
    if [ -L "$mp" ]; then
        local target; target="$(readlink "$mp")"
        rm "$mp"; echo "Unmounted $mp (was -> $target)."
    elif [ -d "$mp" ]; then
        echo "$mp is a real directory, not a mounted venv. Nothing to unmount."
        return 1
    else
        echo "$mp is not mounted. Nothing to unmount."
    fi
}

do_mount() {
    if [ "$USE_CONFIG" = true ]; then
        require_framework || exit 1
        python3 "$FW/mount_mirror.py" --ini "$CONFIG_INI" mount venv
    else
        mount_legacy "$VENV_DIR"
    fi
}

do_unmount() {
    if [ "$USE_CONFIG" = true ]; then
        require_framework || exit 1
        python3 "$FW/mount_mirror.py" --ini "$CONFIG_INI" unmount venv
    else
        unmount_legacy
    fi
}

# ---------------------------------------------------------------------------
# Script self-linking (symlink this script into a project dir)
# ---------------------------------------------------------------------------
do_symlink() {
    local dest="${1:-}"
    # Resolve the REAL script path (follow any symlink chain) so the new link
    # never points at itself.
    local self
    self="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || true)"
    if [ -z "$self" ]; then
        self="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
    fi

    # Default target: the directory the user invoked this from (we already
    # cd'd into PROJECT_ROOT, so use the captured ORIG_PWD). A relative arg is
    # resolved against ORIG_PWD.
    if [ -z "$dest" ]; then
        dest="$ORIG_PWD"
    elif [ "${dest#/}" = "$dest" ]; then
        dest="$ORIG_PWD/$dest"
    fi
    dest="${dest%/}"
    [ -n "$dest" ] || dest="/"

    local link_name="generate_requirements.sh"
    local link_path="$dest/$link_name"

    if [ ! -d "$dest" ]; then
        echo "Creating target dir: $dest"
        mkdir -p "$dest"
    fi

    if [ -L "$link_path" ]; then
        local cur; cur="$(readlink "$link_path")"
        if [ "$cur" = "$self" ]; then
            echo "Already linked: $link_path -> $self"
            return 0
        fi
        rm -f "$link_path"
        ln -s "$self" "$link_path"
        echo "Re-linked $link_path -> $self (was -> $cur)"
        return 0
    fi
    if [ -e "$link_path" ]; then
        echo "Error: $link_path already exists and is not a symlink; refusing to overwrite." >&2
        return 1
    fi
    ln -s "$self" "$link_path"
    echo "Linked $link_path -> $self"
}

# ---------------------------------------------------------------------------
# Venv helpers
# ---------------------------------------------------------------------------
get_venv_python() {
    if [ -f "$VENV_DIR/bin/python3" ]; then
        echo "$VENV_DIR/bin/python3"
    elif [ -f "$VENV_DIR/bin/python" ]; then
        echo "$VENV_DIR/bin/python"
    else
        echo ""
    fi
}

get_req_hash() {
    if [ -f "$DEFAULT_REQ" ]; then
        if command -v md5sum >/dev/null 2>&1; then
            md5sum "$DEFAULT_REQ" | awk '{print $1}'
        elif command -v md5 >/dev/null 2>&1; then
            md5 -q "$DEFAULT_REQ"
        else
            cksum "$DEFAULT_REQ" | awk '{print $1}'
        fi
    else
        echo "missing"
    fi
}

# setup_venv [force_update] [always_install]
#   force_update   true -> pip --force-reinstall everything
#   always_install true -> (re)install requirements even if the cache matches
# debugpy is always ensured (remote debugging needs it in the venv).
setup_venv() {
    local force_update="${1:-false}"
    local always_install="${2:-false}"
    local current_hash
    current_hash=$(get_req_hash)

    if [ ! -d "$VENV_DIR" ]; then
        echo "Creating virtual environment at $VENV_DIR..."
        mkdir -p "$(dirname "$VENV_DIR")"
        python3 -m venv "$VENV_DIR"
        always_install=true
    fi

    PYTHON_EXE=$(get_venv_python)
    if [ -z "$PYTHON_EXE" ]; then
        echo "Error: venv is corrupted or has no python executable: $VENV_DIR" >&2
        echo "  (over sshfs the venv symlinks point at remote interpreters — " >&2
        echo "   run 'setup --remote' / the remote entry to install there)" >&2
        exit 1
    fi

    local needs_install=false
    if [ "$force_update" = true ] || [ "$always_install" = true ]; then
        needs_install=true
    elif [ ! -f "$VENV_DIR/.req_hash" ]; then
        needs_install=true
    elif [ "$(cat "$VENV_DIR/.req_hash")" != "$current_hash" ]; then
        echo "Changes detected in $DEFAULT_REQ..."
        needs_install=true
    fi

    if [ "$needs_install" = true ]; then
        local extra="debugpy"
        if [ "$force_update" = true ]; then
            echo "Performing forced environment upgrade..."
            "$PYTHON_EXE" -m pip install --upgrade pip --no-cache-dir
            if [ -f "$DEFAULT_REQ" ]; then
                echo "Force installing dependencies from $DEFAULT_REQ into $VENV_DIR..."
                "$PYTHON_EXE" -m pip install --upgrade --force-reinstall --no-cache-dir -r "$DEFAULT_REQ" $extra
                echo "$current_hash" > "$VENV_DIR/.req_hash"
            else
                echo "Warning: $DEFAULT_REQ not found. Skipping installation."
            fi
        else
            echo "Updating pip..."
            "$PYTHON_EXE" -m pip install --upgrade pip --quiet
            if [ -f "$DEFAULT_REQ" ]; then
                echo "Syncing dependencies from $DEFAULT_REQ into $VENV_DIR..."
                "$PYTHON_EXE" -m pip install -r "$DEFAULT_REQ" $extra
                echo "$current_hash" > "$VENV_DIR/.req_hash"
            else
                echo "Warning: $DEFAULT_REQ not found. Skipping installation."
            fi
        fi
    else
        echo "Dependencies are up-to-date (cached)."
    fi
}

generate_requirements() {
    PYTHON_EXE=$(get_venv_python)
    if [ -z "$PYTHON_EXE" ]; then
        echo "Error: venv not found. Run '$0 setup' first." >&2
        exit 1
    fi
    local ts; ts=$(date +"%Y%m%d-%H%M%S")
    local out="requirements-$ts.txt"
    "$PYTHON_EXE" -m pip freeze | sed 's/==/>=/' > "$out"
    echo "Generated: $out"
}

# ---------------------------------------------------------------------------
# Venv update (config.ini -> remote venv over SSH; else legacy local)
# ---------------------------------------------------------------------------
update_remote_venv() {  # <remote-subcommand: venv|setup>
    local sub="${1:-venv}"
    [ -n "$REMOTE_USER" ] && [ -n "$REMOTE_IP" ] && [ -n "$REMOTE_DIR" ] || {
        echo "Error: REMOTE_USER/REMOTE_IP/REMOTE_DIR missing in $CONFIG_INI" >&2
        exit 1
    }
    require_remote_venv
    local fw_root="${FW_SERVER%/}/rootscript/generate_requirements.sh"
    echo "Running remote venv '$sub' on ${REMOTE_USER}@${REMOTE_IP}:${REMOTE_VENV} ..."
    # On the server: if REMOTE_DIR/generate_requirements.sh is missing, create
    # it as a symlink to the server framework script so the server runs with
    # its OWN config.ini/requirements.ini. If it cannot be linked, run the
    # framework script directly with PROJECT_ROOT=REMOTE_DIR (the entry script
    # honours an explicit PROJECT_ROOT).
    ssh -i "$SSH_KEY" -o StrictHostKeyChecking=no -o PasswordAuthentication=no \
        -o ConnectTimeout=8 \
        "${REMOTE_USER}@${REMOTE_IP}" \
        "cd '$REMOTE_DIR' || exit 1
FW_ROOT='$fw_root'
# Ensure the server entry is a symlink to the SERVER framework script:
# repair a broken/wrong symlink, create when missing; leave a real file alone.
if [ -L generate_requirements.sh ]; then
    if [ \"\$(readlink generate_requirements.sh)\" != \"\$FW_ROOT\" ] && [ -f \"\$FW_ROOT\" ]; then
        rm -f generate_requirements.sh && ln -s \"\$FW_ROOT\" generate_requirements.sh
    fi
elif [ ! -e generate_requirements.sh ] && [ -f \"\$FW_ROOT\" ]; then
    ln -s \"\$FW_ROOT\" generate_requirements.sh
fi
if [ -e generate_requirements.sh ]; then
    bash generate_requirements.sh $sub
else
    PROJECT_ROOT=\"\$PWD\" bash \"\$FW_ROOT\" $sub
fi"
}

do_venv() {
    local remote_only="${1:-false}"
    local always_install="${2:-false}"
    if [ "$USE_CONFIG" = true ]; then
        if [ "$SIDE" = remote ]; then
            # On the server: install straight into REMOTE_VENV.
            require_remote_venv
            VENV_DIR="$REMOTE_VENV"
            setup_venv "$FORCE_UPDATE" "$always_install"
        else
            # Local: optionally mirror for IntelliSense, then update on the server.
            [ "$remote_only" = true ] || do_mount || true
            update_remote_venv venv
        fi
    else
        if is_yes "$USE_MOUNTED" && [ -n "$REQ_VENV" ]; then
            mount_legacy "$REQ_VENV" || true
        fi
        setup_venv "$FORCE_UPDATE" "$always_install"
    fi
}

# Ensure REMOTE_VENV exists (create if missing) and install requirements + debugpy.
do_setup() {
    local remote_only="${1:-false}"
    if [ "$USE_CONFIG" != true ]; then
        # SETUP=local: no remote venv concept — just ensure the local venv.
        do_venv "$remote_only" true
        return
    fi
    if [ "$SIDE" = remote ]; then
        require_remote_venv
        VENV_DIR="$REMOTE_VENV"
        echo "Ensuring REMOTE_VENV exists (create if missing): $REMOTE_VENV"
        setup_venv false true
    else
        [ "$remote_only" = true ] || do_mount || true
        update_remote_venv setup
    fi
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
first="${1:-}"

# Print the framework home + a newer-script notice on every run (skipped only
# for --help/-h).
if [ "$first" != "--help" ] && [ "$first" != "-h" ]; then
    print_framework_home
    maybe_notice_script_update
fi

case "$first" in
    --help|-h)
        show_help
        exit 0
        ;;
    --where|--info)
        echo "side            = $SIDE"
        echo "setup           = $SETUP (source: $VENV_SOURCE)"
        echo "config.ini      = $HAS_CONFIG ($CONFIG_INI)"
        echo "requirements.ini= $REQ_INI"
        echo "framework       = ${FW:-<not found>}"
        echo "framework_self  = ${FW_SELF:-<unset>}  (script_dir/..)"
        echo "framework_script= ${FW_SCRIPT:-<unset>}  (framework rootscript copy)"
        echo "script_self     = ${SELF_REAL:-<unset>}  (this file, symlinks resolved)"
        echo "script_is_copy  = ${SCRIPT_IS_COPY}"
        echo "framework_dir   = ${FW_DIR_INI:-<unset>}  (requirements.ini)"
        echo "framework_local = ${FW_LOCAL:-<unset>}"
        echo "framework_server= ${FW_SERVER:-<unset>}"
        echo "venv_dir        = ${VENV_DIR:-<unset>}"
        echo "requirements    = $DEFAULT_REQ"
        echo "run_file        = ${RUN_FILE:-<unset>}"
        echo "local_dir       = ${LOCAL_DIR:-<unset>}"
        echo "remote_dir      = ${REMOTE_DIR:-<unset>}"
        echo "remote_venv     = ${REMOTE_VENV:-<unset>}"
        echo "remote          = ${REMOTE_USER:-<unset>}@${REMOTE_IP:-<unset>}"
        exit 0
        ;;
    --g)
        generate_requirements
        exit 0
        ;;
    --update)
        FORCE_UPDATE=true
        do_venv
        echo "Environment updated successfully."
        exit 0
        ;;
    --self-update|--update-self|self-update)
        do_self_update
        exit $?
        ;;
    --mount)
        do_mount
        exit 0
        ;;
    --unmount)
        do_unmount
        exit $?
        ;;
    symlink|link)
        shift || true
        do_symlink "${1:-}"
        exit $?
        ;;
    setup)
        shift || true
        REMOTE_ONLY=false
        if [ "${1:-}" = "--remote" ]; then
            REMOTE_ONLY=true
            shift
        fi
        do_setup "$REMOTE_ONLY"
        exit 0
        ;;
    venv)
        shift || true
        REMOTE_ONLY=false
        if [ "${1:-}" = "--remote" ]; then
            REMOTE_ONLY=true
            shift
        fi
        do_venv "$REMOTE_ONLY"
        exit 0
        ;;
esac

# Run a python script inside the venv (legacy behaviour).
if [[ "$first" == *.py ]]; then
    setup_venv false
    PYTHON_EXE=$(get_venv_python)
    shift
    echo "Running $first..."
    "$PYTHON_EXE" "$first" "$@"
    exit 0
fi

# Framework modes (former run.sh / dispatcher.sh).
case "$first" in
    pipeline|debug|manager|server|delete-logs|mount|tester|gen|generate|sync-fw|sync|push|sync-project)
        dispatch "$@"
        ;;
esac

# Default: update the venv; if a legacy run_script is configured, run it.
if [ "$USE_CONFIG" = true ]; then
    do_venv
    echo "Environment is ready (venv: ${VENV_DIR:-<unset>}, source: $VENV_SOURCE)."
else
    setup_venv false
    if [ -n "$RUN_SCRIPT" ]; then
        PYTHON_EXE=$(get_venv_python)
        echo "Running $RUN_SCRIPT (configured via $REQ_INI run_script)..."
        "$PYTHON_EXE" "$RUN_SCRIPT" "$@"
    else
        echo "Environment is ready ($VENV_DIR, source: $VENV_SOURCE)."
    fi
fi

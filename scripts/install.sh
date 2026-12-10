#!/usr/bin/env bash
# install.sh — install/link the copilot-cli-toolkit into a user's Copilot CLI
# setup, making this repository the source of truth for the tools.
#
# By default, files are installed as SYMLINKS pointing back into this repo
# checkout, so a `git pull` (or `scripts/update.sh`) immediately updates the
# live tools with no re-install step. Use --copy to install plain file
# copies instead (e.g. for environments where symlinks are undesirable).
#
# Usage:
#   scripts/install.sh [--copy] [--dry-run] [--prefix DIR]
#
#   --copy       Install copies instead of symlinks.
#   --dry-run    Print what would happen without changing anything.
#   --prefix DIR Override the executables' install directory
#                (default: "$HOME/.local/bin"). Must be non-empty. Relative
#                paths are canonicalized to an absolute path (resolved
#                against the current directory) before use, so the
#                manifest recorded for `scripts/uninstall.sh` is correct
#                regardless of which directory install.sh is later re-run
#                from. If you pass a `~`-prefixed path, quote it so your
#                shell doesn't mangle it, but be aware `~` is expanded by
#                your shell BEFORE install.sh ever sees it — a literally
#                quoted `--prefix '~/bin'` is treated as a literal
#                subdirectory named "~", not $HOME/bin. Use an unquoted
#                `--prefix ~/bin` or an explicit `--prefix "$HOME/bin"`.
#
# Idempotent: running this script repeatedly is safe. Any pre-existing file
# at a destination that isn't already managed by this toolkit is backed up
# (never deleted) before being replaced. The legacy pricing config
# (model-pricing.json) and the legacy company fixed per-request charge config
# (request-pricing.json) are each only ever copied into place if they do not
# already exist at the destination — never overwritten or symlinked. Both are
# INACTIVE: the report now uses GitHub's official per-token rates, which
# copilot-task-report.py fetches and caches at runtime
# (~/.copilot/task-reports/official-pricing-cache.json) — the installer
# makes no network request and writes no pricing cache.
#
# Install and uninstall never interleave: a real (non-dry) install holds the
# same exclusive lock as scripts/uninstall.sh
# (~/.copilot-cli-toolkit/.uninstall.lock, flock, needs python3) for its
# whole run, and refuses — before changing anything — while that lock is
# busy or an interrupted/unfinished uninstall is pending
# (~/.copilot-cli-toolkit/uninstall-journal.json; finish it with
# scripts/uninstall.sh first). A dry run only checks for the journal.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

MODE="symlink"
DRY_RUN=false
BIN_PREFIX="$HOME/.local/bin"
FUSION_COPILOT_HOME="${COPILOT_HOME:-$HOME/.copilot}"
COPILOT_HOME="$HOME/.copilot"

STATE_DIR="$HOME/.copilot-cli-toolkit"
MANIFEST_FILE="$STATE_DIR/install-manifest.txt"
BACKUP_ROOT="$STATE_DIR/backups"

BOLD='\033[1m'
GREEN='\033[32m'
YELLOW='\033[33m'
DIM='\033[2m'
RESET='\033[0m'

usage() {
  # Print the header comment block (everything from line 2 up to the first
  # non-comment line), rather than a brittle fixed line range that silently
  # truncates whenever the header comment grows or shrinks.
  awk 'NR==1{next} /^#/{sub(/^# ?/, ""); print; next} {exit}' "$0"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --copy) MODE="copy"; shift ;;
    --dry-run) DRY_RUN=true; shift ;;
    --prefix)
      if [[ $# -lt 2 ]]; then
        echo "Error: --prefix requires a directory argument." >&2
        usage >&2
        exit 1
      fi
      if [[ -z "$2" ]]; then
        echo "Error: --prefix requires a non-empty directory argument." >&2
        usage >&2
        exit 1
      fi
      BIN_PREFIX="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

# Canonicalize a (possibly relative) --prefix to an absolute path *before*
# it's used to build any destination/manifest paths below. Without this,
# a relative --prefix recorded verbatim in the manifest would only ever
# resolve correctly if scripts/uninstall.sh (or a later scripts/install.sh
# re-run) happened to be invoked from the exact same working directory —
# silently breaking uninstall from anywhere else. This doesn't resolve
# symlinks or ".." segments (no realpath/readlink -f dependency, to stay
# portable to macOS's stock toolchain); it only guarantees the result is
# absolute.
if [[ "$BIN_PREFIX" != /* ]]; then
  BIN_PREFIX="$(pwd)/$BIN_PREFIX"
fi

# Validate the Fusion seed before any install changes, including creation of
# the install lock directory. This is read-only and also runs for dry runs.
command -v python3 >/dev/null 2>&1 || { echo "Error: python3 is required for Fusion preflight; nothing was changed." >&2; exit 1; }
if ! COPILOT_HOME="$FUSION_COPILOT_HOME" python3 "$REPO_ROOT/bin/copilot-model-refresh.py" fusion-seed \
    --source "$REPO_ROOT/config/fusion-pools.json" --preflight; then
  echo "Error: Fusion seed preflight failed; nothing was changed." >&2
  exit 1
fi

# Exclusive install/uninstall lock, shared with scripts/toolkit_uninstall.py.
# The lock belongs to fd 8 of this shell (opened below, never closed until
# exit): a short python3 child takes flock(2) on the inherited descriptor
# after checking that it is a single-linked regular file you own and is
# exactly the non-symlink entry at the lock path (checked again after the
# lock is taken). The kernel releases it if this script
# dies. Busy, unsafe or unavailable -> refuse, nothing changed.
TOOLKIT_LOCK="$STATE_DIR/.uninstall.lock"
TOOLKIT_LOCK_PY='
import fcntl, os, stat, sys
path = sys.argv[1]
st = os.fstat(8)
try:
    lst = os.lstat(path)
except OSError:
    sys.exit(3)
if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1 or stat.S_ISLNK(lst.st_mode)
        or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino)):
    sys.exit(3)
try:
    fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
except OSError:
    sys.exit(2)
# Re-check after locking: still the same single-linked entry at the path.
st = os.fstat(8)
try:
    lst = os.lstat(path)
except OSError:
    sys.exit(3)
if st.st_nlink != 1 or stat.S_ISLNK(lst.st_mode) or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino):
    sys.exit(3)
'
refuse_install() {
  echo "Error: $*; nothing was changed." >&2
  exit 1
}
stop_install() {
  echo "Error: $*; the install stopped before its next change (re-run it once the cause is resolved)." >&2
  exit 1
}
# Re-validated before every change: the lock path must still name the file
# this shell holds locked on fd 8 (single-linked, not a symlink). A
# replaced or re-linked lock means another install/uninstall could hold a
# second lock, so the install stops.
TOOLKIT_LOCK_CHECK_PY='
import os, stat, sys
st = os.fstat(8)
try:
    lst = os.lstat(sys.argv[1])
except OSError:
    sys.exit(3)
ok = (st.st_nlink == 1 and stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(lst.st_mode)
      and (st.st_dev, st.st_ino) == (lst.st_dev, lst.st_ino))
sys.exit(0 if ok else 3)
'
toolkit_lock_check() {
  $DRY_RUN && return 0
  python3 -c "$TOOLKIT_LOCK_CHECK_PY" "$TOOLKIT_LOCK" \
    || stop_install "the lock $TOOLKIT_LOCK was replaced or re-linked while this install held it (another install or uninstall may be running)"
}
if ! $DRY_RUN; then
  command -v python3 >/dev/null 2>&1 || refuse_install "python3 is required to take the install/uninstall lock"
  if [[ -L "$STATE_DIR" ]] || { [[ -e "$STATE_DIR" ]] && [[ ! -d "$STATE_DIR" ]]; }; then
    refuse_install "$STATE_DIR is not a plain folder"
  fi
  mkdir -p "$STATE_DIR"
  if [[ -L "$TOOLKIT_LOCK" ]] || { [[ -e "$TOOLKIT_LOCK" ]] && [[ ! -f "$TOOLKIT_LOCK" ]]; }; then
    refuse_install "the lock $TOOLKIT_LOCK is not a regular file"
  fi
  exec 8>>"$TOOLKIT_LOCK" || refuse_install "cannot open the lock $TOOLKIT_LOCK"
  lock_rc=0
  python3 -c "$TOOLKIT_LOCK_PY" "$TOOLKIT_LOCK" || lock_rc=$?
  case "$lock_rc" in
    0) ;;
    1) refuse_install "an uninstall (or another install) is running" ;;
    *) refuse_install "cannot take the install/uninstall lock $TOOLKIT_LOCK safely" ;;
  esac
fi

# Checked under the lock: a pending uninstall journal means an uninstall was
# interrupted or could not finish its restores; installing now would change
# the paths its plan refers to.
UNINSTALL_JOURNAL="$STATE_DIR/uninstall-journal.json"
if [[ -e "$UNINSTALL_JOURNAL" || -L "$UNINSTALL_JOURNAL" ]]; then
  echo "Error: an unfinished uninstall is pending ($UNINSTALL_JOURNAL)." >&2
  echo "Run scripts/uninstall.sh again to finish it first; nothing was changed." >&2
  exit 1
fi


log() { echo -e "$*"; }
run_note() { $DRY_RUN && log "${DIM}[dry-run]${RESET} $*" || true; }

mkdir_p() {
  local dir="$1"
  if $DRY_RUN; then
    [[ -d "$dir" ]] || run_note "mkdir -p $dir"
  else
    mkdir -p "$dir"
  fi
}

# Timestamp helper, portable across BSD/GNU date (no args needed here, but
# kept consistent with bin/copilot-s's approach for this repo's conventions).
timestamp() { date +%Y%m%d-%H%M%S; }

is_managed_path() {
  # True if $1 is listed in the install manifest (i.e. this toolkit put it
  # there), so it is safe to overwrite/replace without a backup.
  local target="$1"
  [[ -f "$MANIFEST_FILE" ]] || return 1
  grep -Fxq "$target" "$MANIFEST_FILE"
}

record_managed_path() {
  local target="$1"
  $DRY_RUN && return 0
  # The manifest write is a change too: never after the lock stopped
  # matching.
  toolkit_lock_check
  mkdir -p "$STATE_DIR"
  touch "$MANIFEST_FILE"
  if ! grep -Fxq "$target" "$MANIFEST_FILE"; then
    echo "$target" >> "$MANIFEST_FILE"
  fi
}

remove_stale_managed_path() {
  # remove_stale_managed_path TARGET REASON
  #
  # Safely removes a retired toolkit file (e.g. a superseded helper or a
  # deleted agent) and atomically prunes it from the install manifest —
  # but ONLY when it's clearly this toolkit's own doing: either recorded
  # in the install manifest, or a symlink pointing back into this repo
  # checkout. A file at TARGET that isn't ours (an unmanaged file, or a
  # symlink pointing somewhere else entirely) is left completely alone,
  # with a clear message explaining why.
  local target="$1" reason="$2"
  [[ -e "$target" || -L "$target" ]] || return 0

  local is_ours=false
  if is_managed_path "$target"; then
    is_ours=true
  elif [[ -L "$target" ]]; then
    local link_target
    link_target="$(readlink "$target")"
    [[ "$link_target" != /* ]] && link_target="$(dirname "$target")/$link_target"
    case "$link_target" in
      "$REPO_ROOT"/*) is_ours=true ;;
    esac
  fi

  if ! $is_ours; then
    log "  ${DIM}left in place${RESET} $target (not managed by this toolkit — remove it yourself if it's no longer needed)"
    return 0
  fi

  if $DRY_RUN; then
    run_note "remove stale toolkit-managed $target ($reason)"
    return 0
  fi

  toolkit_lock_check
  rm -f "$target"
  if [[ -f "$MANIFEST_FILE" ]]; then
    local grep_rc=0
    grep -Fxv "$target" "$MANIFEST_FILE" > "$MANIFEST_FILE.tmp" 2>/dev/null || grep_rc=$?
    # grep's exit status distinguishes "removed a matching line" (0) and
    # "no lines matched / file now empty" (1) — both are a safe, valid
    # result to move into place — from a genuine read/write failure (>=2,
    # e.g. permission denied, disk error), where $MANIFEST_FILE.tmp could
    # be empty/truncated garbage. Only ever overwrite the real manifest
    # (atomically, via mv) in the first two cases; on a real error,
    # discard the tmp file and warn instead of risking wiping out the
    # install manifest.
    if [[ $grep_rc -le 1 ]]; then
      mv "$MANIFEST_FILE.tmp" "$MANIFEST_FILE"
    else
      rm -f "$MANIFEST_FILE.tmp"
      log "  ${YELLOW}warning:${RESET} could not update $MANIFEST_FILE after removing $target (grep exit $grep_rc) — manifest left untouched; it may still list the now-removed path"
    fi
  fi
  log "  ${YELLOW}removed${RESET} stale toolkit-managed $target ($reason)"
}

backup_if_needed() {
  # If $1 exists, is not already a symlink pointing at $2, and is not a
  # path this toolkit itself manages, move it aside into a timestamped
  # backup directory (preserving the original as-is) before we replace it.
  local dest="$1" want_target="$2"
  [[ -e "$dest" || -L "$dest" ]] || return 0

  if [[ "$MODE" == "symlink" && -L "$dest" ]]; then
    local current_target
    current_target="$(readlink "$dest")"
    if [[ "$current_target" == "$want_target" ]]; then
      return 0  # already correct
    fi
  fi
  # (In --copy mode a symlink, even one to the source, is never "already
  # correct": it is replaced below if managed, backed up otherwise.)

  if is_managed_path "$dest" && { [[ -L "$dest" ]] || [[ ! -d "$dest" ]]; }; then
    # Previously installed by this toolkit (e.g. a --copy install being
    # switched to --copy again, or a stale symlink target) — safe to
    # replace directly, no user data at risk. Only a file or symlink is
    # removed (never recursively); a folder now at a managed path is backed
    # up below like any unmanaged entry.
    if $DRY_RUN; then
      run_note "replace previously-managed $dest"
    else
      toolkit_lock_check
      rm -f "$dest"
    fi
    return 0
  fi

  # Every backup gets its own freshly created folder
  # backups/<timestamp>-<random>/ (mktemp -d: atomic, never an existing
  # folder), so two backups within the same second can never land on, or
  # overwrite, an earlier backup.
  local ts backup_dir backup_path
  ts="$(timestamp)"
  if $DRY_RUN; then
    run_note "back up existing $dest -> $BACKUP_ROOT/$ts-XXXXXX$dest"
  else
    toolkit_lock_check
    mkdir -p "$BACKUP_ROOT"
    backup_dir="$(mktemp -d "$BACKUP_ROOT/$ts-XXXXXX")" || stop_install "cannot create a backup folder in $BACKUP_ROOT"
    backup_path="$backup_dir$dest"
    mkdir -p "$(dirname "$backup_path")"
    mv "$dest" "$backup_path"
    mkdir -p "$STATE_DIR"
    echo "$(basename "$backup_dir")|$dest|$backup_path" >> "$STATE_DIR/backup-manifest.txt"
    log "  ${YELLOW}backed up${RESET} pre-existing $dest -> ${DIM}$backup_path${RESET}"
  fi
}

# Remove every line equal to $1 from the install manifest: a fresh O_EXCL
# temp file in the state folder, fsync, atomic rename over the manifest
# (no fixed temp name, nothing reopened by path). Used only after a
# placement found something else at the destination.
TOOLKIT_MANIFEST_DROP_PY='
import os, secrets, stat, sys
state_dir, entry = sys.argv[1], sys.argv[2]
name = "install-manifest.txt"
dfd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
    except FileNotFoundError:
        sys.exit(0)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            sys.exit(3)
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    lines = b"".join(chunks).split(b"\n")
    target = os.fsencode(entry)
    if target not in lines:
        sys.exit(0)
    kept = [line for line in lines if line and line != target]
    tmp = ".%s.%s.tmp" % (name, secrets.token_hex(6))
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    try:
        os.fchmod(out, stat.S_IMODE(st.st_mode))
        data = b"".join(line + b"\n" for line in kept)
        view = memoryview(data)
        while view:
            view = view[os.write(out, view):]
        os.fsync(out)
    finally:
        os.close(out)
    os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    os.fsync(dfd)
finally:
    os.close(dfd)
'
toolkit_manifest_drop() {
  $DRY_RUN && return 0
  toolkit_lock_check
  python3 -c "$TOOLKIT_MANIFEST_DROP_PY" "$STATE_DIR" "$1" \
    || stop_install "could not drop $1 from $MANIFEST_FILE; remove that line yourself before re-running the installer"
}

# Copy-mode placement that never replaces anything: the destination is
# created with O_CREAT|O_EXCL|O_NOFOLLOW (fails if anything — even a
# dangling symlink — appeared there after it was moved aside). Mode: the
# source's permission bits under the umask, plus execute bits for commands.
# Copy-mode placement that never replaces anything, bound to a pending
# placement record ($STATE_DIR/install-pending.json, private, atomic):
#   1. record {dest, no inode yet}; 2. create the destination with
#   O_CREAT|O_EXCL|O_NOFOLLOW (fails if anything — even a dangling symlink —
#   is there); 3. record its device/inode; 4. write, chmod, fsync.
# The caller records the manifest line and then clears the record. If a run
# stops anywhere in between, the next run's `resolve` removes the leftover
# ONLY if it is provably this record's own file (recorded inode); without a
# recorded inode, or with any other file there, it stops and changes
# nothing (see below). Exit status 2: something already existed at the
# destination (nothing written, record cleared); other non-zero: failed.
# Mode: the source's permission bits under the umask, plus execute bits for
# commands.
TOOLKIT_PLACE_PY='
import json, os, secrets, stat, sys

PENDING = "install-pending.json"


def open_state(state_dir):
    return os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def write_pending(dfd, record):
    data = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    tmp = ".%s.%s.tmp" % (PENDING, secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, PENDING, src_dir_fd=dfd, dst_dir_fd=dfd)
    os.fsync(dfd)


def read_pending(dfd):
    try:
        fd = os.open(PENDING, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise ValueError("not a private regular file")
        raw = os.read(fd, 65536)
    finally:
        os.close(fd)
    rec = json.loads(raw.decode("utf-8"))
    ok = (isinstance(rec, dict) and set(rec) == {"dest", "dev", "ino"} and isinstance(rec["dest"], str)
          and rec["dest"].startswith("/")
          and ((rec["dev"] is None and rec["ino"] is None)
               or (isinstance(rec["dev"], int) and isinstance(rec["ino"], int))))
    if not ok:
        raise ValueError("malformed")
    return rec


def clear_pending(dfd):
    try:
        os.unlink(PENDING, dir_fd=dfd)
    except FileNotFoundError:
        pass
    os.fsync(dfd)


cmd, state_dir = sys.argv[1], sys.argv[2]
dfd = open_state(state_dir)
if cmd == "place":
    src, dest, make_exec = sys.argv[3], sys.argv[4], sys.argv[5] == "true"
    umask = os.umask(0)
    os.umask(umask)
    mode = os.stat(src).st_mode & 0o777 & ~umask
    if make_exec:
        mode |= 0o111 & ~umask
    with open(src, "rb") as f:
        data = f.read()
    write_pending(dfd, {"dest": dest, "dev": None, "ino": None})
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        clear_pending(dfd)
        sys.exit(2)
    try:
        st = os.fstat(fd)
        write_pending(dfd, {"dest": dest, "dev": st.st_dev, "ino": st.st_ino})
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
elif cmd == "clear":
    clear_pending(dfd)
elif cmd in ("resolve", "check"):
    # Exit 0: nothing pending (or the destination is gone: record cleared);
    # 4: unreadable record; 5: something is at the destination that cannot
    # be proven to be the file of the record; 6: the destination still has
    # the recorded inode (an incomplete copy). Nothing is ever removed or
    # modified here: 5 and 6 need you to check the path. "check" is the
    # read-only (dry-run) variant.
    try:
        rec = read_pending(dfd)
    except (OSError, ValueError, UnicodeDecodeError):
        sys.exit(4)
    if rec is None:
        sys.exit(0)
    try:
        st = os.lstat(rec["dest"])
    except FileNotFoundError:
        st = None
    if st is None:
        if cmd == "resolve":
            clear_pending(dfd)
        sys.exit(0)
    print(rec["dest"])
    if (rec["ino"] is None or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or (st.st_dev, st.st_ino) != (rec["dev"], rec["ino"])):
        sys.exit(5)
    sys.exit(6)
else:
    sys.exit(64)
'
toolkit_place() {
  python3 -c "$TOOLKIT_PLACE_PY" "$@"
}

# An earlier install that stopped during a copy left a pending placement
# record ($STATE_DIR/install-pending.json). If its destination is gone the
# record is cleared. If anything is there — even the very inode the record
# names — the install stops and changes nothing: it never removes or
# modifies that file, because a check followed by a delete cannot exclude
# a concurrent replacement. Check the path yourself: remove it if it is the
# incomplete toolkit copy, or remove the record if it is your own file (the
# installer then backs it up as usual), then re-run.
if [[ -d "$STATE_DIR" && ! -L "$STATE_DIR" ]]; then
  pending_mode=resolve
  $DRY_RUN && pending_mode=check
  if ! $DRY_RUN; then
    toolkit_lock_check
  fi
  pending_rc=0
  pending_dest="$(python3 -c "$TOOLKIT_PLACE_PY" "$pending_mode" "$STATE_DIR")" || pending_rc=$?
  case "$pending_rc" in
    0) ;;
    4) refuse_install "the pending placement record $STATE_DIR/install-pending.json is unreadable or not private; review it" ;;
    5) refuse_install "an interrupted install left something at $pending_dest that cannot be proven to be the installer's incomplete copy (record $STATE_DIR/install-pending.json); it was left untouched — remove it yourself if it is an incomplete toolkit copy, or remove that record if it is your own file, then re-run" ;;
    6) refuse_install "an interrupted install left an incomplete copy at $pending_dest (it still has the inode recorded in $STATE_DIR/install-pending.json); it was left untouched — remove it yourself (or, if you put your own file there, remove that record), then re-run" ;;
    *) refuse_install "cannot check the pending placement record $STATE_DIR/install-pending.json" ;;
  esac
fi

install_one() {
  # install_one SRC DEST [executable]
  local src="$1" dest="$2" make_exec="${3:-false}"
  local want_target="$src"

  toolkit_lock_check
  mkdir_p "$(dirname "$dest")"
  # Already exactly what this install would create: nothing to change.
  if [[ "$MODE" == "symlink" && -L "$dest" && "$(readlink "$dest")" == "$want_target" ]] \
     || { [[ "$MODE" == "copy" && -f "$dest" && ! -L "$dest" ]] && is_managed_path "$dest" && cmp -s "$src" "$dest"; }; then
    if ! $DRY_RUN; then
      if [[ "$MODE" == "copy" && "$make_exec" == "true" ]]; then
        chmod +x "$dest"
      fi
      record_managed_path "$dest"
    fi
    log "  ${GREEN}installed${RESET} $dest -> $([[ "$MODE" == "symlink" ]] && echo "$src (symlink)" || echo "copy of $src") (already up to date)"
    return 0
  fi
  backup_if_needed "$dest" "$want_target"

  if $DRY_RUN; then
    if [[ "$MODE" == "symlink" ]]; then
      run_note "ln -s $src $dest"
    else
      run_note "cp $src $dest"
    fi
    return 0
  fi

  # Never replaces anything: if something appeared at $dest after it was
  # moved aside, the install stops instead of overwriting it, and $dest is
  # dropped from the manifest so a re-run backs that entry up instead of
  # replacing it as toolkit-managed.
  toolkit_lock_check
  if [[ "$MODE" == "symlink" ]]; then
    if ! ln -s "$src" "$dest"; then
      toolkit_manifest_drop "$dest"
      stop_install "$dest appeared while installing; it was not overwritten"
    fi
  else
    # Bound to the pending placement record (see TOOLKIT_PLACE_PY): a copy
    # that is created but not completed is recognised on the next run by
    # its recorded inode — never inferred from the manifest, never backed
    # up as your original.
    local place_rc=0
    toolkit_place place "$STATE_DIR" "$src" "$dest" "$make_exec" || place_rc=$?
    if [[ $place_rc -eq 2 ]]; then
      toolkit_manifest_drop "$dest"
      stop_install "$dest appeared while installing; it was not overwritten"
    elif [[ $place_rc -ne 0 ]]; then
      stop_install "$dest could not be written completely; the next run of the installer replaces that incomplete copy (identified by the inode it recorded)"
    fi
  fi
  record_managed_path "$dest"
  if [[ "$MODE" != "symlink" ]]; then
    toolkit_lock_check
    toolkit_place clear "$STATE_DIR" || stop_install "could not clear $STATE_DIR/install-pending.json"
  fi
  log "  ${GREEN}installed${RESET} $dest -> $([[ "$MODE" == "symlink" ]] && echo "$src (symlink)" || echo "copy of $src")"
}

log "${BOLD}copilot-cli-toolkit installer${RESET} (mode: $MODE$($DRY_RUN && echo ", dry-run"))"
log "Repository: $REPO_ROOT"
log ""

# --- Executables ---
# Keep this list (and the agents/instructions/config destinations below) in
# sync with MANAGED_BIN_TOOLS / MANAGED_COPILOT_FILES in
# scripts/toolkit_uninstall.py, which only removes that inventory.
log "${BOLD}Executables${RESET} -> $BIN_PREFIX"
mkdir_p "$BIN_PREFIX"
install_one "$REPO_ROOT/bin/copilot-s" "$BIN_PREFIX/copilot-s" true
install_one "$REPO_ROOT/bin/copilot-task-report.py" "$BIN_PREFIX/copilot-task-report.py" true
install_one "$REPO_ROOT/bin/copilot-session-cleanup.py" "$BIN_PREFIX/copilot-session-cleanup.py" true
install_one "$REPO_ROOT/bin/copilot-report-cleanup.py" "$BIN_PREFIX/copilot-report-cleanup.py" true
# Shared purge engine (a library, not a command) loaded by both cleanup
# helpers from their own real directory: the repo for symlink installs, this
# prefix for --copy installs — so it must sit next to them.
install_one "$REPO_ROOT/bin/copilot_quarantine_purge.py" "$BIN_PREFIX/copilot_quarantine_purge.py"
install_one "$REPO_ROOT/bin/copilot-model-refresh.py" "$BIN_PREFIX/copilot-model-refresh.py" true
# Reviewed third-party comparison registry + parser (a library, not a
# command) loaded by copilot-model-refresh.py from its own real directory,
# so it must sit next to it. Without it menu p still works (official
# evidence only) and says third-party comparisons are unavailable.
install_one "$REPO_ROOT/bin/copilot_model_benchmarks.py" "$BIN_PREFIX/copilot_model_benchmarks.py"
install_one "$REPO_ROOT/bin/copilot-session-report.py" "$BIN_PREFIX/copilot-session-report.py" true

# --- Remove a stale pre-2.0 copilot-jira-report.py helper, if present ---
# Only ever touches it when it's clearly this toolkit's own doing (see
# remove_stale_managed_path above). A copilot-jira-report.py that isn't
# ours is left completely alone.
remove_stale_managed_path "$BIN_PREFIX/copilot-jira-report.py" "superseded by copilot-task-report.py"

# --- Agents ---
log ""
log "${BOLD}Agents${RESET} -> $COPILOT_HOME/agents"
mkdir_p "$COPILOT_HOME/agents"
for agent_file in "$REPO_ROOT"/agents/*.agent.md; do
  name="$(basename "$agent_file")"
  install_one "$agent_file" "$COPILOT_HOME/agents/$name"
done

# --- Remove the retired fixer agent, if present ---
# The agent-pipeline redesign folded targeted-fix work directly into
# coder/senior-coder and deleted agents/fixer.agent.md from this repo, so
# it's no longer part of the *.agent.md glob above and won't get
# reinstalled. Only ever removed when it's clearly this toolkit's own
# doing (manifest-managed, or a symlink pointing back into this repo
# checkout) — see remove_stale_managed_path above. An unmanaged
# fixer.agent.md (e.g. a user's own custom agent that happens to share
# the name) is left completely alone.
remove_stale_managed_path "$COPILOT_HOME/agents/fixer.agent.md" "retired — fixes are now handled by coder/senior-coder"

# --- Orchestrator instructions ---
log ""
log "${BOLD}Orchestrator instructions${RESET} -> $COPILOT_HOME/copilot-instructions.md"
install_one "$REPO_ROOT/instructions/copilot-instructions.md" "$COPILOT_HOME/copilot-instructions.md"

# --- Structured routing defaults ---
log ""
log "${BOLD}Agent routing defaults${RESET} -> $COPILOT_HOME/agent-routing.yaml"
install_one "$REPO_ROOT/config/agent-routing.yaml" "$COPILOT_HOME/agent-routing.yaml"

# --- Curated model role catalog (read by copilot-model-refresh.py, menu p) ---
# Toolkit-managed like agent-routing.yaml (symlink/copy, replaced on update).
# The user's own refresh state, pins, availability list and local catalog
# overlay live in $COPILOT_HOME/model-refresh/ and are never touched here.
log ""
log "${BOLD}Model role catalog${RESET} -> $COPILOT_HOME/model-role-catalog.json"
install_one "$REPO_ROOT/config/model-role-catalog.json" "$COPILOT_HOME/model-role-catalog.json"

# Advisory Fusion pools are personal after the initial copy, even for
# symlink installations. Never replace an existing pool on an upgrade.
log ""
log "${BOLD}Advisory Fusion pools${RESET} -> $FUSION_COPILOT_HOME/model-refresh/fusion-pools.json"
if $DRY_RUN; then
  run_note "seed $FUSION_COPILOT_HOME/model-refresh/fusion-pools.json from $REPO_ROOT/config/fusion-pools.json if absent"
else
  toolkit_lock_check
  COPILOT_HOME="$FUSION_COPILOT_HOME" python3 "$REPO_ROOT/bin/copilot-model-refresh.py" fusion-seed \
    --source "$REPO_ROOT/config/fusion-pools.json" \
    || stop_install "could not safely seed the advisory Fusion pools"
fi

# --- Legacy data migration ---
# Force any pre-2.0 ~/.copilot/jira-reports data (and its edited pricing
# config) to migrate into ~/.copilot/task-reports *now*, before the
# copy-if-absent pricing install below runs — otherwise a fresh default
# pricing file could get written first and the user's edited legacy one
# would then be skipped as "already exists". copilot-task-report.py runs
# this migration on every invocation (including `ensure-marker`), so this
# is just forcing it to happen at a convenient, deterministic point.
if $DRY_RUN; then
  run_note "python3 $REPO_ROOT/bin/copilot-task-report.py ensure-marker (also runs one-time legacy migration)"
elif command -v python3 >/dev/null 2>&1; then
  toolkit_lock_check
  marker_warnings="$(python3 "$REPO_ROOT/bin/copilot-task-report.py" ensure-marker 2>&1 >/dev/null || true)"
  # Discard stdout (nothing useful there for this call), but never
  # silently drop stderr: a successful (exit 0) migration can still print
  # actionable warnings (e.g. an unresolved legacy-migration conflict) that
  # must reach the user, not just failures. Stay quiet only when there is
  # truly nothing to report.
  if [[ -n "$marker_warnings" ]]; then
    log "  ${YELLOW}${marker_warnings}${RESET}"
  fi
fi

# --- Legacy pricing config: copy-only-if-absent, never overwrite user edits ---
# Inactive (kept for reference/compatibility): the report's USD estimate
# comes from the official GitHub pricing cache managed at runtime.
log ""
log "${BOLD}Pricing config${RESET} (legacy, inactive — official GitHub rates are fetched automatically) -> $COPILOT_HOME/task-reports/model-pricing.json"
pricing_dest="$COPILOT_HOME/task-reports/model-pricing.json"
mkdir_p "$(dirname "$pricing_dest")"
if [[ -e "$pricing_dest" ]]; then
  log "  ${DIM}skipped${RESET} (already exists — your edits are preserved): $pricing_dest"
else
  if $DRY_RUN; then
    run_note "cp $REPO_ROOT/config/model-pricing.json $pricing_dest"
  else
    toolkit_lock_check
    place_rc=0
    toolkit_place place "$STATE_DIR" "$REPO_ROOT/config/model-pricing.json" "$pricing_dest" false || place_rc=$?
    if [[ $place_rc -eq 2 ]]; then
      stop_install "$pricing_dest appeared while installing; it was not overwritten"
    elif [[ $place_rc -ne 0 ]]; then
      stop_install "$pricing_dest could not be written completely; the next run of the installer replaces that incomplete copy (identified by the inode it recorded)"
    fi
    toolkit_lock_check
    toolkit_place clear "$STATE_DIR" || stop_install "could not clear $STATE_DIR/install-pending.json"
    log "  ${GREEN}installed${RESET} $pricing_dest (initial copy — edit freely, future installs won't touch it)"
  fi
fi

# --- Legacy company fixed per-request charge config: copy-only-if-absent ---
# Same pattern as the pricing config above: never overwritten, so local
# edits are preserved. Inactive: no longer rendered in the default report.
log ""
log "${BOLD}Company request-pricing config${RESET} (legacy, inactive) -> $COPILOT_HOME/task-reports/request-pricing.json"
request_pricing_dest="$COPILOT_HOME/task-reports/request-pricing.json"
mkdir_p "$(dirname "$request_pricing_dest")"
if [[ -e "$request_pricing_dest" ]]; then
  log "  ${DIM}skipped${RESET} (already exists — your edits are preserved): $request_pricing_dest"
else
  if $DRY_RUN; then
    run_note "cp $REPO_ROOT/config/request-pricing.json $request_pricing_dest"
  else
    toolkit_lock_check
    place_rc=0
    toolkit_place place "$STATE_DIR" "$REPO_ROOT/config/request-pricing.json" "$request_pricing_dest" false || place_rc=$?
    if [[ $place_rc -eq 2 ]]; then
      stop_install "$request_pricing_dest appeared while installing; it was not overwritten"
    elif [[ $place_rc -ne 0 ]]; then
      stop_install "$request_pricing_dest could not be written completely; the next run of the installer replaces that incomplete copy (identified by the inode it recorded)"
    fi
    toolkit_lock_check
    toolkit_place clear "$STATE_DIR" || stop_install "could not clear $STATE_DIR/install-pending.json"
    log "  ${GREEN}installed${RESET} $request_pricing_dest (initial copy — edit freely, future installs won't touch it)"
  fi
fi

log ""
if $DRY_RUN; then
  log "${YELLOW}Dry run complete — no changes were made.${RESET}"
else
  log "${GREEN}Install complete.${RESET} Make sure $BIN_PREFIX is on your PATH."
  log "Verify with: copilot-s --help  (or) /agent inside a copilot session"
fi
